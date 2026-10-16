"""Action gate: policy decides between running an agent's handler now or proposing it."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agenttel_server.models.capabilities import ToolCallContext
from agenttel_server.platform import actions


@pytest.fixture
def gate(monkeypatch):
    """Isolated handlers and pending store; approval workflow and audit log mocked."""
    monkeypatch.setattr(actions, "_HANDLERS", {})
    monkeypatch.setattr(actions, "_pending_actions", {})
    workflow = SimpleNamespace(create_request=AsyncMock(), resolve=AsyncMock())
    audit = SimpleNamespace(log_action=AsyncMock())
    monkeypatch.setattr("agenttel_server.platform.approval.approval_workflow", workflow)
    monkeypatch.setattr("agenttel_server.platform.audit.audit_logger", audit)
    return SimpleNamespace(workflow=workflow, audit=audit, monkeypatch=monkeypatch)


def _decide(gate, decision: str) -> None:
    from agenttel_server.platform.policy import policy_engine

    gate.monkeypatch.setattr(
        policy_engine, "evaluate_full", lambda *a, **k: SimpleNamespace(decision=decision)
    )


def _ctx() -> ToolCallContext:
    return ToolCallContext(tenant_id="t1", caller_agent_id="slo-agent")


def _recording_handler(calls: list):
    async def handler(params: dict, context: ToolCallContext, service: str) -> dict:
        calls.append((params, service))
        return {"success": True, "message": "done"}

    return handler


async def test_auto_approved_action_runs_its_handler_and_is_audited(gate):
    calls: list = []
    actions.register_action_handler("do_thing", _recording_handler(calls))
    _decide(gate, "auto-approve")

    out = await actions.execute_or_propose(
        "do_thing", "slo-agent", {"x": 1}, "Do the thing", "low", _ctx(), service="svc",
    )

    assert out["executed"] is True and out["result"]["success"] is True
    assert calls == [({"x": 1}, "svc")]
    gate.audit.log_action.assert_awaited_once()
    gate.workflow.create_request.assert_not_awaited()


async def test_governed_action_becomes_a_proposal_named_after_its_agent(gate):
    calls: list = []
    actions.register_action_handler("do_thing", _recording_handler(calls))
    _decide(gate, "require-approval")

    out = await actions.execute_or_propose(
        "do_thing", "error-budget-agent", {}, "Freeze deploys", "high", _ctx(),
    )

    assert out["executed"] is False and out["proposal"]["status"] == "pending"
    assert calls == []
    kwargs = gate.workflow.create_request.await_args.kwargs
    assert kwargs["reasoning"] == "error-budget-agent proposes: Freeze deploys"


async def test_approving_a_proposal_runs_the_handler(gate):
    calls: list = []
    actions.register_action_handler("do_thing", _recording_handler(calls))
    _decide(gate, "require-approval")
    proposed = await actions.execute_or_propose("do_thing", "slo-agent", {"y": 2}, "d", "medium", _ctx())

    out = await actions.approve_and_execute(proposed["action_id"], user_id="u1", comment="Looks right")

    assert out["success"] is True and calls == [({"y": 2}, "")]
    decision = gate.workflow.resolve.await_args.args[1]
    assert decision.approved is True and decision.comment == "Looks right"
    assert (await actions.approve_and_execute(proposed["action_id"]))["success"] is False


async def test_rejecting_a_proposal_never_runs_the_handler(gate):
    calls: list = []
    actions.register_action_handler("do_thing", _recording_handler(calls))
    _decide(gate, "require-approval")
    proposed = await actions.execute_or_propose("do_thing", "slo-agent", {}, "d", "medium", _ctx())

    out = await actions.reject_action(proposed["action_id"], reason="not now")

    assert out["success"] is True and calls == []
    assert gate.workflow.resolve.await_args.args[1].comment == "not now"


async def test_unknown_action_type_fails_cleanly(gate):
    _decide(gate, "auto-approve")
    out = await actions.execute_or_propose("no_such_action", "slo-agent", {}, "d", "low", _ctx())
    assert out["result"]["success"] is False
    assert out["result"]["message"] == "Unknown action type: no_such_action"


async def test_policy_failure_defaults_to_approval(gate):
    from agenttel_server.platform.policy import policy_engine

    def boom(*a, **k):
        raise RuntimeError("policy down")

    gate.monkeypatch.setattr(policy_engine, "evaluate_full", boom)
    out = await actions.execute_or_propose("do_thing", "slo-agent", {}, "d", "low", _ctx())
    assert out["executed"] is False


def test_each_agent_registers_its_own_actions():
    import agenttel_server.agents.error_budget.actions  # noqa: F401
    import agenttel_server.agents.slo.actions  # noqa: F401

    expected = {
        "create_slo", "adjust_slo_target",
        "enforce_deploy_freeze", "lift_deploy_freeze",
    }
    assert expected <= set(actions._HANDLERS)
