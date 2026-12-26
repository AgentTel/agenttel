"""The agents' one action gate (platform/actions.py gate_action), each way it decides.

    policy ──▶ auto-approve ──▶ the run, which writes its row
           ├─ require-approval ──▶ a request, one row pending
           ├─ record-only ──▶ one row skipped
           ├─ deny, rate-limited, a type on no list ──▶ one row denied
           └─ an engine that raises ──▶ raises: nothing runs, no row, nobody asked

Each outcome has exactly one audit row, and nothing runs or asks unless the policy says so.
"""

from __future__ import annotations

import logging
import uuid

import pytest

from agenttel_server.agents.base import BaseAgent
from agenttel_server.models.agent import RECORDED_ONLY_STATUS, AgentAction, AgentConfig, AgentStatus
from agenttel_server.platform import policy as policy_module
from agenttel_server.platform.actions import DENIED_RESULT, gate_action
from agenttel_server.platform.approval import approval_workflow
from agenttel_server.platform.audit import audit_logger
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.policy import TenantActionCaps, policy_engine


class _GateAgent(BaseAgent):
    """An agent whose act() is the gate's, as every agent's is, and whose run is counted."""

    audits_own_actions = True

    def __init__(self) -> None:
        super().__init__("gate-test-agent", "Gate test agent", "test")
        self.status = AgentStatus.RUNNING
        self.ran: list[str] = []
        self.asked_before: list[str] = []

    async def observe(self) -> dict[str, object]:
        return {}

    async def reason(self, observations: dict[str, object]) -> dict[str, object]:
        return {}

    async def decide(self, analysis: dict[str, object]) -> list[AgentAction]:
        return []

    async def act(self, action: AgentAction) -> AgentAction:
        return await gate_action(self, action, before_ask=self._before_ask)

    async def _before_ask(self, action: AgentAction) -> None:
        self.asked_before.append(action.id)

    async def execute(self, action: AgentAction) -> AgentAction:
        self.ran.append(action.id)
        action.status = "executed"
        action.result = "done"
        await audit_logger.log_action(
            agent_id=self.id, action_type=action.action_type, description=action.description,
            input_data=action.params, status="executed",
        )
        return action


def _action(action_type: str) -> AgentAction:
    return AgentAction(
        id=str(uuid.uuid4()), agent_id="gate-test-agent", action_type=action_type,
        description=f"Test {action_type}", params={"service": "checkout"}, tenant_id=get_tenant_id(),
    )


async def _rows() -> list[tuple[str, str]]:
    return [(e.action_type, e.status) for e in await audit_logger.list_entries(agent_id="gate-test-agent")]


def _agent(policy: str) -> _GateAgent:
    agent = _GateAgent()
    agent.config = AgentConfig(policy=policy)
    return agent


async def test_auto_approve_runs_it_once_and_its_run_writes_the_one_row():
    agent = _agent("auto-approve")
    result = await agent.act(_action("custom_alert"))
    assert result.status == "executed"
    assert agent.ran == [result.id]
    assert await approval_workflow.list_all() == []
    assert await _rows() == [("custom_alert", "executed")]


async def test_a_safe_type_runs_under_require_approval():
    agent = _agent("require-approval")
    result = await agent.act(_action("budget_warning"))
    assert result.status == "executed" and agent.ran == [result.id]
    assert await _rows() == [("budget_warning", "executed")]


async def test_require_approval_asks_once_and_runs_nothing():
    agent = _agent("require-approval")
    result = await agent.act(_action("enforce_deployment_freeze"))
    assert result.status == "pending_approval"
    assert agent.ran == []
    assert agent.asked_before == [result.id]
    requests = await approval_workflow.list_all()
    assert [(r.action_id, r.action_type) for r in requests] == [(result.id, "enforce_deployment_freeze")]
    assert await _rows() == [("enforce_deployment_freeze", "pending_approval")]


async def test_record_only_records_it_and_neither_runs_nor_asks():
    agent = _agent("record-only")
    result = await agent.act(_action("enforce_deployment_freeze"))
    assert result.status == RECORDED_ONLY_STATUS
    assert agent.ran == [] and agent.asked_before == []
    assert await approval_workflow.list_all() == []
    assert await _rows() == [("enforce_deployment_freeze", RECORDED_ONLY_STATUS)]


@pytest.mark.parametrize("policy", ["auto-approve", "require-approval"])
async def test_a_denied_type_is_refused_with_one_row(policy):
    agent = _agent(policy)
    result = await agent.act(_action("drop_data"))
    assert (result.status, result.result) == ("denied", DENIED_RESULT)
    assert agent.ran == [] and agent.asked_before == []
    assert await approval_workflow.list_all() == []
    assert await _rows() == [("drop_data", "denied")]


@pytest.mark.parametrize("policy", ["auto-approve", "require-approval"])
async def test_a_type_on_no_list_is_denied_and_logged_whatever_the_tenants_policy(policy, caplog):
    """Deny by default: a tenant's auto-approve doesn't run a type nobody decided about, nor asks a person about it."""
    agent = _agent(policy)
    with caplog.at_level(logging.WARNING, logger="agenttel_server.platform.policy"):
        result = await agent.act(_action("restart_everything"))
    assert result.status == "denied"
    assert agent.ran == [] and agent.asked_before == []
    assert await approval_workflow.list_all() == []
    assert await _rows() == [("restart_everything", "denied")]
    assert "restart_everything" in caplog.text and policy_module.UNREGISTERED_REASON in caplog.text


async def test_a_rate_limited_action_is_refused_as_a_denied_one(monkeypatch):
    """Past its cap the action doesn't run and nobody is asked, as for a denied one; under it, it runs."""
    monkeypatch.setattr(policy_engine, "_tenant_caps", TenantActionCaps({"custom_alert": 1}))
    agent = _agent("auto-approve")
    first = await agent.act(_action("custom_alert"))
    second = await agent.act(_action("custom_alert"))
    assert (first.status, second.status) == ("executed", "denied")
    assert agent.ran == [first.id]
    assert sorted(await _rows()) == [("custom_alert", "denied"), ("custom_alert", "executed")]


async def test_an_ask_counts_against_the_cap(monkeypatch):
    monkeypatch.setattr(policy_engine, "_tenant_caps", TenantActionCaps({"enforce_deployment_freeze": 1}))
    agent = _agent("require-approval")
    assert (await agent.act(_action("enforce_deployment_freeze"))).status == "pending_approval"
    assert (await agent.act(_action("enforce_deployment_freeze"))).status == "denied"
    assert len(await approval_workflow.list_all()) == 1


async def test_a_policy_that_cant_be_evaluated_raises_and_does_nothing(monkeypatch):
    """Fail closed: the cycle drops the action (and gives its stamps back); no row says something happened."""
    def broken(*args, **kwargs):
        raise RuntimeError("policy store down")

    monkeypatch.setattr(policy_engine, "evaluate", broken)
    agent = _agent("auto-approve")
    with pytest.raises(RuntimeError):
        await agent.act(_action("custom_alert"))
    assert agent.ran == [] and await approval_workflow.list_all() == []
    assert await _rows() == []


async def test_through_a_cycle_a_refused_action_still_has_one_row():
    """act_on_decided passes it through the gate: one row, the refusal's; no second one from the scheduler."""
    agent = _agent("auto-approve")
    done = await agent.act_on_decided([_action("restart_everything")])
    await agent.audit_actions(done)
    assert [a.status for a in done] == ["denied"]
    assert await _rows() == [("restart_everything", "denied")]
