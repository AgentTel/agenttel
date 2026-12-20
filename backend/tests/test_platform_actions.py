"""Action gate: policy decides between running an agent's handler now or proposing it."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agenttel_server.models.capabilities import ToolCallContext
from agenttel_server.platform import actions


@pytest.fixture
def gate(monkeypatch):
    """Isolated handlers; approval workflow and audit log mocked.

    Approving and rejecting run through the real approval workflow:
    tests/test_approvals_run.py."""
    monkeypatch.setattr(actions, "_HANDLERS", {})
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


@pytest.mark.parametrize(("decision", "ran", "asked", "rows"), [
    ("auto-approve", 1, 0, 1),
    ("require-approval", 0, 1, 0),
    ("record-only", 0, 0, 1),
    ("deny", 0, 0, 1),
    ("rate-limited", 0, 0, 1),
])
async def test_each_decision_runs_asks_and_records_what_it_says(gate, decision, ran, asked, rows):
    """Of the five decisions, only auto-approve runs the handler and only require-approval asks a person. A denied
    or rate-limited action is refused whoever asked for it: no handler, no request, one row, and the tool call fails
    with "Denied by policy", so no caller reads it as waiting for approval."""
    from agenttel_server.models.capabilities import ToolFailedError

    calls: list = []
    actions.register_action_handler("do_thing", _recording_handler(calls))
    _decide(gate, decision)

    try:
        out = await actions.execute_or_propose(
            "do_thing", "slo-agent", {"x": 1}, "Do the thing", "low", _ctx(), service="svc",
        )
    except ToolFailedError as refused:
        out = str(refused)

    counts = (len(calls), gate.workflow.create_request.await_count, gate.audit.log_action.await_count)
    assert counts == (ran, asked, rows)
    if decision in ("deny", "rate-limited"):
        assert out == "Denied by policy"
        [row] = gate.audit.log_action.await_args_list
        assert {k: row.kwargs[k] for k in ("action_type", "description", "input_data", "output_data", "status")} == {
            "action_type": "do_thing", "description": "Do the thing", "input_data": {"x": 1}, "output_data": {},
            "status": "denied",
        }
    else:
        assert isinstance(out, dict)


@pytest.mark.parametrize("decision", ["deny", "rate-limited"])
async def test_a_refusal_whose_row_cant_be_written_still_refuses(gate, decision, caplog):
    """The row is logged as lost, and the action is still refused: nothing runs and nobody is asked."""
    from agenttel_server.models.capabilities import ToolFailedError

    calls: list = []
    actions.register_action_handler("do_thing", _recording_handler(calls))
    _decide(gate, decision)
    gate.audit.log_action.side_effect = RuntimeError("db blip")

    with pytest.raises(ToolFailedError, match="^Denied by policy$"):
        await actions.execute_or_propose("do_thing", "slo-agent", {}, "Do the thing", "low", _ctx())

    assert calls == []
    gate.workflow.create_request.assert_not_awaited()
    assert "Couldn't write the row of do_thing that slo-agent's policy refused" in caplog.text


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
        "enforce_deployment_freeze", "lift_deploy_freeze",
    }
    assert expected <= set(actions._HANDLERS)
