"""Each agent action is audited once.

    agent.run_cycle() ──▶ act()/execute() ──▶ audit entry (agents with audits_own_actions:
                                                the SLO, Error Budget and custom agents)
    scheduler._record_actions() ──▶ audit entry only for agents that don't audit their own

Before, the scheduler logged every action a cycle returned and the SLO and Error
Budget agents logged them too, so every warning, report and proposal appeared twice.

The one row says how the action ended: a failed run is one failed row with its reason,
and what fails after the row (an event, a list in memory) leaves the action done.
"""

from __future__ import annotations

import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents.base import BaseAgent
from agenttel_server.agents.coordinator import coordinator
from agenttel_server.agents.error_budget import ErrorBudgetAgent
from agenttel_server.agents.scheduler import AgentScheduler
from agenttel_server.agents.slo import SloAgent
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentAction, AgentConfig, AgentStatus
from agenttel_server.models.capabilities import ACTION_FAILED_MESSAGE
from agenttel_server.models.slo import SloBudget, SloDefinition, SloProposal, SloType
from agenttel_server.platform.audit import audit_logger
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.gate_scope import in_the_gate
from agenttel_server.platform.notifications import notification_service
from agenttel_server.ws.events import event_bus
from tests.test_record_only_sweep import AGENTS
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
    actions = [AgentAction(id=str(uuid.uuid4()), agent_id=agent.id, action_type="observe", description=f"look {i}", tenant_id=get_tenant_id()) for i in range(2)]

    await AgentScheduler._record_actions(agent, actions)

    assert await _audited(agent.id) == Counter({("observe", "look 0"): 1, ("observe", "look 1"): 1})


@pytest.mark.parametrize("audits_own", [True, False])
async def test_an_action_the_agent_cant_carry_out_is_audited_once(audits_own):
    agent = _QuietAgent(audits_own=audits_own)
    action = AgentAction(id=str(uuid.uuid4()), agent_id=agent.id, action_type="no_such_action", description="impossible", tenant_id=get_tenant_id())

    with in_the_gate(agent.id):  # as an approved request's run is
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
        tenant_id=get_tenant_id(),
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
        tenant_id=get_tenant_id(),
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


# ---------------------------------------------------------------------------
# The SLO and Error Budget agents: the one row says how the action ended
# ---------------------------------------------------------------------------


async def _down(*args, **kwargs):
    raise RuntimeError("down")


async def _nothing(*args, **kwargs):
    return 0


@pytest.fixture
def quiet(monkeypatch):
    """No agent events or notifications go out: only the audit rows count here."""
    monkeypatch.setattr(coordinator, "publish_event", _nothing)
    monkeypatch.setattr(notification_service, "send", _nothing)


async def _one_cycle(monkeypatch, agent, action_type: str, params: dict) -> AgentAction:
    """Run one real cycle that decides ``action_type``, and return the action it returned."""
    agent.status = AgentStatus.RUNNING
    agent.config = AgentConfig(policy="auto-approve")
    action = AgentAction(
        id=str(uuid.uuid4()), agent_id=agent.id, action_type=action_type,
        description=f"Audit once {action_type}", params=params,
                                                 tenant_id=get_tenant_id(),
    )

    async def observe():
        return {"seen": 1}

    async def reason(observations):
        return {}

    async def decide(analysis):
        return [action]

    async def learn(actions):
        return None

    for name, fake in (("observe", observe), ("reason", reason), ("decide", decide), ("learn", learn)):
        monkeypatch.setattr(agent, name, fake)

    [returned] = await agent.run_cycle()
    await AgentScheduler._record_actions(agent, [returned])
    return returned


async def _a_waiting_proposal() -> dict:
    """Re-check params that apply: the proposal they name is saved and waiting."""
    params = AGENTS["slo-agent"][1]["recheck_slo_proposals"]
    [recheck] = params["rechecks"]
    proposal = SloProposal(
        id=str(uuid.uuid4()), agent_id="slo-agent", service_name="checkout", operation_name="POST /pay",
        slo_type=SloType.AVAILABILITY, proposed_target=recheck["from_target"], reasoning="Normal error rate",
        observed_baseline=0.9996, headroom_pct=4.0,
    )
    await storage.save_slo_proposal(proposal)
    return {"rechecks": [{**recheck, "proposal_id": proposal.id}]}


async def _its_params(agent_id: str, action_type: str) -> dict:
    if action_type == "recheck_slo_proposals":
        return await _a_waiting_proposal()
    params = dict(AGENTS[agent_id][1][action_type])
    if action_type == "lift_deployment_freeze":  # a freeze to lift: with none, the lift does nothing
        await storage.start_deploy_freeze(str(params["service"]), reason="r", started_by=agent_id)
    return params


def _event_cant_go_out(monkeypatch, agent):
    monkeypatch.setattr(event_bus, "publish", _down)


def _agent_event_cant_go_out(monkeypatch, agent):
    monkeypatch.setattr(coordinator, "publish_event", _down)


def _memory_list_cant_be_written(monkeypatch, agent):
    monkeypatch.setattr(agent.memory, "append_to_list", _down)
    monkeypatch.setattr(agent.memory, "set", _down)


# What runs after an action's row. The Error Budget agent's handlers already guard theirs:
# its cases hold that in place.
AFTER_THE_ROW = [
    ("slo-agent", "propose_slo", _event_cant_go_out),
    ("slo-agent", "propose_slo", _agent_event_cant_go_out),
    ("slo-agent", "recheck_slo_proposals", _event_cant_go_out),
    ("slo-agent", "burn_rate_alert", _event_cant_go_out),
    ("slo-agent", "burn_rate_alert", _memory_list_cant_be_written),
    ("slo-agent", "burn_rate_alert", _agent_event_cant_go_out),
    ("slo-agent", "burn_rate_alert_cleared", _agent_event_cant_go_out),
    ("slo-agent", "burn_rate_alert_cleared", _memory_list_cant_be_written),
    ("slo-agent", "recommend_target_adjustment", _event_cant_go_out),
    ("slo-agent", "recommend_target_adjustment", _memory_list_cant_be_written),
    ("slo-agent", "slo_risk_warning", _event_cant_go_out),
    ("slo-agent", "slo_risk_warning", _memory_list_cant_be_written),
    ("slo-agent", "incident_budget_impact", _event_cant_go_out),
    ("slo-agent", "incident_budget_impact", _memory_list_cant_be_written),
    ("slo-agent", "generate_slo_report", _event_cant_go_out),
    ("error-budget-agent", "enforce_deployment_freeze", _event_cant_go_out),
    ("error-budget-agent", "lift_deployment_freeze", _event_cant_go_out),
    ("error-budget-agent", "budget_warning", _event_cant_go_out),
    ("error-budget-agent", "recommend_budget_reallocation", _event_cant_go_out),
    ("error-budget-agent", "generate_budget_report", _event_cant_go_out),
]


@pytest.mark.parametrize(
    ("agent_id", "action_type", "breaks"), AFTER_THE_ROW,
    ids=[f"{agent_id}/{action_type}/{breaks.__name__.lstrip('_')}" for agent_id, action_type, breaks in AFTER_THE_ROW],
)
async def test_a_failure_after_the_row_leaves_the_action_done(monkeypatch, quiet, agent_id, action_type, breaks):
    agent = AGENTS[agent_id][0]()
    params = await _its_params(agent_id, action_type)
    breaks(monkeypatch, agent)

    action = await _one_cycle(monkeypatch, agent, action_type, params)

    assert action.status == "executed", action.result
    rows = await audit_logger.list_entries(agent_id=agent.id)
    assert [(e.action_type, e.status, e.outcome) for e in rows] == [(action_type, "executed", "executed")]


def _proposal_cant_be_saved(monkeypatch, agent):
    monkeypatch.setattr(storage, "save_slo_proposal", _down)


def _report_cant_be_stored(monkeypatch, agent):
    monkeypatch.setattr(agent.memory, "set", _down)


def _proposal_cant_be_read(monkeypatch, agent):
    monkeypatch.setattr(storage, "get_slo_proposal", _down)


def _freeze_cant_start(monkeypatch, agent):
    monkeypatch.setattr(storage, "start_deploy_freeze", _down)


def _freeze_cant_be_lifted(monkeypatch, agent):
    monkeypatch.setattr(storage, "lift_deploy_freeze", _down)


BEFORE_THE_ROW = [
    ("slo-agent", "propose_slo", _proposal_cant_be_saved),
    ("slo-agent", "generate_slo_report", _report_cant_be_stored),
    ("slo-agent", "recheck_slo_proposals", _proposal_cant_be_read),
    ("error-budget-agent", "enforce_deployment_freeze", _freeze_cant_start),
    ("error-budget-agent", "lift_deployment_freeze", _freeze_cant_be_lifted),
]


@pytest.mark.parametrize(
    ("agent_id", "action_type", "breaks"), BEFORE_THE_ROW,
    ids=[f"{agent_id}/{action_type}/{breaks.__name__.lstrip('_')}" for agent_id, action_type, breaks in BEFORE_THE_ROW],
)
async def test_a_failed_run_is_one_failed_row_with_its_reason(monkeypatch, quiet, agent_id, action_type, breaks):
    agent = AGENTS[agent_id][0]()
    params = await _its_params(agent_id, action_type)
    breaks(monkeypatch, agent)

    action = await _one_cycle(monkeypatch, agent, action_type, params)

    assert (action.status, action.result) == ("failed", ACTION_FAILED_MESSAGE)  # its text stays in the log
    [row] = await audit_logger.list_entries(agent_id=agent.id)
    assert (row.status, row.outcome, row.outcome_detail) == ("failed", "failed", ACTION_FAILED_MESSAGE)
