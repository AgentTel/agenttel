"""Each agent action is audited once (#198).

    agent.run_cycle() ──▶ act()/execute() ──▶ audit entry (agents with audits_own_actions:
                                                the SLO, Error Budget and custom agents)
    scheduler._record_actions() ──▶ audit entry only for agents that don't audit their own

Before, the scheduler logged every action a cycle returned and the SLO and Error
Budget agents logged them too, so every warning, report and proposal appeared twice.
"""

from __future__ import annotations

import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents.base import BaseAgent
from agenttel_server.agents.error_budget import ErrorBudgetAgent
from agenttel_server.agents.scheduler import AgentScheduler
from agenttel_server.agents.slo import SloAgent
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentAction, AgentConfig, AgentStatus
from agenttel_server.models.slo import SloBudget, SloDefinition, SloType
from agenttel_server.platform.audit import audit_logger
from tests.test_slo_agent import _seed_service


async def _audited(agent_id: str) -> Counter:
    return Counter((e.action_type, e.description) for e in await audit_logger.list_entries(agent_id=agent_id, limit=500))


async def test_an_error_budget_warning_is_audited_once(monkeypatch):
    def no_llm(*args, **kwargs):
        raise RuntimeError("no LLM in this test")

    monkeypatch.setattr("agenttel_server.agents.error_budget.agent.get_provider_for_scope", no_llm)
    agent = ErrorBudgetAgent()
    agent.status = AgentStatus.RUNNING
    agent.config = AgentConfig(policy="require-approval")
    slo = SloDefinition(
        id=str(uuid.uuid4()), name="checkout-availability", service_name="checkout",
        slo_type=SloType.AVAILABILITY, target=0.999, window_days=30,
        created_at=datetime.now(timezone.utc) - timedelta(days=30),
    )
    await storage.save_slo(slo)
    await storage.save_slo_budget(SloBudget(slo_id=slo.id, budget_remaining=0.4, burn_rate=2.0))

    actions = []
    for _ in range(2):  # the first cycle learns the zone; the warning comes with it or the next
        cycle = await agent.run_cycle()
        await AgentScheduler._record_actions(agent, cycle)
        actions += cycle

    warnings = [a for a in actions if a.action_type == "budget_warning"]
    assert warnings, [a.action_type for a in actions]
    audited = await _audited(agent.id)
    for action in actions:
        assert audited[(action.action_type, action.description)] == 1, action.action_type


async def test_slo_proposals_are_audited_once(monkeypatch):
    monkeypatch.setattr(
        "agenttel_server.agents.slo.agent.get_provider_for_scope",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no LLM in this test")),
    )
    await _seed_service()
    agent = SloAgent()
    agent.status = AgentStatus.RUNNING

    actions = await agent.run_cycle()
    await AgentScheduler._record_actions(agent, actions)

    assert any(a.action_type == "propose_slo" for a in actions), [a.action_type for a in actions]
    audited = await _audited(agent.id)
    for action in actions:
        assert audited[(action.action_type, action.description)] == 1, action.action_type


class _QuietAgent(BaseAgent):
    """An agent whose act() writes no audit entry: the scheduler writes it for it."""

    def __init__(self, audits_own: bool = False) -> None:
        super().__init__(agent_id=f"quiet-{uuid.uuid4().hex[:6]}", name="Quiet", description="test agent")
        self.audits_own_actions = audits_own

    async def observe(self):
        return {}

    async def reason(self, observations):
        return {}

    async def decide(self, analysis):
        return []

    async def act(self, action):
        return action


async def test_the_scheduler_audits_for_agents_that_dont():
    agent = _QuietAgent()
    actions = [AgentAction(id=str(uuid.uuid4()), agent_id=agent.id, action_type="observe", description=f"look {i}") for i in range(2)]

    await AgentScheduler._record_actions(agent, actions)

    assert await _audited(agent.id) == Counter({("observe", "look 0"): 1, ("observe", "look 1"): 1})


@pytest.mark.parametrize("audits_own", [True, False])
async def test_an_action_the_agent_cant_carry_out_is_audited_once(audits_own):
    agent = _QuietAgent(audits_own=audits_own)
    action = AgentAction(id=str(uuid.uuid4()), agent_id=agent.id, action_type="no_such_action", description="impossible")

    action = await agent.execute(action)
    await AgentScheduler._record_actions(agent, [action])

    assert action.status == "failed"
    assert await _audited(agent.id) == Counter({("no_such_action", "impossible"): 1})


async def test_a_custom_agent_alert_is_audited_once():
    from agenttel_server.agents.custom.agent import CustomAgent

    agent = CustomAgent({
        "agent_id": f"custom-{uuid.uuid4().hex[:6]}",
        "rules": [{"name": "errors", "metric": "error_rate", "condition": "gt", "threshold": 0.05}],
    })
    agent.config = AgentConfig(policy="auto-approve")
    action = AgentAction(
        id=str(uuid.uuid4()), agent_id=agent.id, action_type="custom_alert", description="errors high",
        params={"rule_name": "errors", "service": "checkout", "operation": "POST /pay", "severity": "high"},
    )

    action = await agent.act(action)
    await AgentScheduler._record_actions(agent, [action])

    assert action.status == "executed"
    assert await _audited(agent.id) == Counter({("custom_alert", "errors high"): 1})


async def test_a_custom_agent_alert_is_returned_and_audited_when_its_event_cant_go_out(monkeypatch):
    """The row says executed, so the action is too: an event that can't go out doesn't undo it."""
    from agenttel_server.agents.custom.agent import CustomAgent
    from agenttel_server.ws.events import event_bus

    async def down(*args, **kwargs):
        raise RuntimeError("down")

    monkeypatch.setattr(event_bus, "publish", down)
    agent = CustomAgent({
        "agent_id": f"custom-{uuid.uuid4().hex[:6]}",
        "rules": [{"name": "errors", "metric": "error_rate", "condition": "gt", "threshold": 0.05}],
    })
    agent.status = AgentStatus.RUNNING
    agent.config = AgentConfig(policy="auto-approve")
    action = AgentAction(
        id=str(uuid.uuid4()), agent_id=agent.id, action_type="custom_alert", description="errors high",
        params={"rule_name": "errors", "service": "checkout", "operation": "POST /pay", "severity": "high"},
    )

    async def observe():
        return {"seen": 1}

    async def reason(observations):
        return {}

    async def decide(analysis):
        return [action]

    for name, fake in (("observe", observe), ("reason", reason), ("decide", decide)):
        monkeypatch.setattr(agent, name, fake)

    [returned] = await agent.run_cycle()
    await AgentScheduler._record_actions(agent, [returned])

    assert returned.status == "executed"
    [row] = await audit_logger.list_entries(agent_id=agent.id)
    assert (row.status, row.outcome, row.service, row.operation) == ("executed", "executed", "checkout", "POST /pay")
