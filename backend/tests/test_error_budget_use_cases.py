"""Error Budget agent QA: the six use cases from the agent-readiness sheet (EB-UC-01..06).

Each test seeds SLO budgets, runs real agent cycles on the heuristic path (no
LLM), and checks what a user would see: zone events, warnings, freeze
proposals, approvals and freezes.

    seeded SLO budget ──▶ observe ──▶ zone per service ──▶ decide
        ├─ zone changed ─────────▶ BUDGET_ZONE_CHANGED (from_zone → to_zone)
        ├─ yellow / orange ──────▶ budget_warning (on entering the zone)
        ├─ red, sustained ───────▶ enforce_deployment_freeze ──▶ approval (require-approval)
        └─ frozen, recovered ────▶ lift_deployment_freeze
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents.coordinator import coordinator
from agenttel_server.agents.error_budget import ErrorBudgetAgent
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentConfig, AgentStatus
from agenttel_server.models.approval import ApprovalDecision
from agenttel_server.models.events import EventType
from agenttel_server.models.slo import SloBudget, SloDefinition, SloType
from agenttel_server.platform.approval import approval_workflow
from tests.sli_traffic import write_history, write_traffic


@pytest.fixture
def agent(monkeypatch):
    """A running Error Budget agent on the heuristic path, registered so approvals run through it."""
    from agenttel_server.agents.registry import agent_registry

    def no_llm(*args, **kwargs):
        raise RuntimeError("no LLM in this test")

    monkeypatch.setattr("agenttel_server.agents.error_budget.agent.get_provider_for_scope", no_llm)
    previous = agent_registry.get("error-budget-agent")
    eb = ErrorBudgetAgent()
    eb.status = AgentStatus.RUNNING
    eb.config = AgentConfig(policy="require-approval")
    agent_registry.register(eb)
    yield eb
    agent_registry.unregister(eb.id)
    if previous is not None:
        agent_registry.register(previous)


async def _slo(service: str = "checkout", target: float = 0.999, age_days: float = 30) -> SloDefinition:
    slo = SloDefinition(
        id=str(uuid.uuid4()), name=f"{service}-availability", service_name=service,
        slo_type=SloType.AVAILABILITY, target=target, window_days=30,
        created_at=datetime.now(timezone.utc) - timedelta(days=age_days),
    )
    await storage.save_slo(slo)
    return slo


async def _budget(slo: SloDefinition, remaining: float, burn: float = 1.0) -> None:
    await storage.save_slo_budget(SloBudget(slo_id=slo.id, budget_remaining=remaining, burn_rate=burn))


async def _cycles(agent: ErrorBudgetAgent, slo: SloDefinition, remaining: list[float]) -> list:
    """One cycle per budget value; returns every action the agent took."""
    taken = []
    for value in remaining:
        await _budget(slo, value, burn=2.0 if value < 0.5 else 0.5)
        taken.extend(await agent.run_cycle())
    return taken


def _zone_events() -> list[tuple[str, str]]:
    return [
        (str(e.data.get("from_zone")), str(e.data.get("to_zone", e.data.get("zone"))))
        for e in coordinator.recent_events()
        if e.event_type == EventType.BUDGET_ZONE_CHANGED and e.source_agent == "error-budget-agent"
    ]


async def _pending_freezes(service: str) -> list:
    return [
        a for a in await approval_workflow.list_pending()
        if a.action_type == "enforce_deployment_freeze" and a.params.get("service") == service
    ]


# --- EB-UC-01 Per-SLO budget tracking ----------------------------------------------------


async def test_uc01_budget_remaining_for_a_steady_error_rate(memory_telemetry_store):
    """Errors at half the allowed rate for a whole window leave half the budget,
    measured from the spans served over the 30 days."""
    slo = await _slo()
    now = datetime.now(timezone.utc)
    for day in range(30):  # one weighted batch a day, the newest an hour ago
        await write_traffic(memory_telemetry_store, "checkout", "", requests=10_000, errors=5,
                            at=now - timedelta(days=day, hours=1))

    budget = (await ErrorBudgetAgent().observe())["budgets"][0]

    assert budget["slo_id"] == slo.id
    assert budget["budget_remaining"] == pytest.approx(0.5, abs=0.001)


# --- EB-UC-02 Burn rate computation --------------------------------------------------------


async def test_uc02_burn_rate_is_error_rate_over_allowed_error_rate(memory_telemetry_store):
    await _slo()
    await write_history(memory_telemetry_store, "checkout", "")
    await write_traffic(memory_telemetry_store, "checkout", "", requests=10_000, errors=20)  # 0.2% in the last hour

    budget = (await ErrorBudgetAgent().observe())["budgets"][0]

    assert budget["burn_rate"] == pytest.approx(2.0)  # 0.2% against 0.1% allowed


# --- EB-UC-03 Zone change events ------------------------------------------------------------


async def test_uc03_zone_changes_publish_one_event_each(agent):
    slo = await _slo()
    await _cycles(agent, slo, [0.8, 0.8, 0.4, 0.4, 0.4, 0.2, 0.2, 0.8])
    assert _zone_events() == [("green", "yellow"), ("yellow", "orange"), ("orange", "green")]


async def test_uc03_a_warning_is_issued_once_per_zone_not_every_cycle(agent):
    slo = await _slo()
    taken = await _cycles(agent, slo, [0.4] * 8)
    warnings = [a for a in taken if a.action_type == "budget_warning"]
    assert len(warnings) == 1, [a.description for a in warnings]


# --- EB-UC-04 SLO Agent coordination ----------------------------------------------------------


async def test_uc04_the_slo_agent_receives_zone_changes(agent):
    from agenttel_server.agents.slo import SloAgent

    slo_agent = SloAgent()
    try:
        slo = await _slo()
        await _cycles(agent, slo, [0.8, 0.4])
        received = slo_agent.memory.get("event_budget_zones", [])
        assert [(r["data"].get("from_zone"), r["data"].get("to_zone")) for r in received] == [("green", "yellow")]
    finally:
        coordinator.unsubscribe(slo_agent.id, EventType.BUDGET_ZONE_CHANGED)


# --- EB-UC-05 Budget exhaustion handling -------------------------------------------------------


async def test_uc05_exhausted_budget_asks_for_one_freeze_approval(agent):
    slo = await _slo()
    await _cycles(agent, slo, [0.0] * 8)

    pending = await _pending_freezes("checkout")
    assert len(pending) == 1, [p.description for p in pending]
    assert pending[0].risk_level == "high"

    approved = await approval_workflow.resolve(pending[0].id, ApprovalDecision(approved=True, decided_by="ops"))
    assert approved.execution_status == "executed"
    assert await storage.get_active_deploy_freeze("checkout") is not None

    await _cycles(agent, slo, [0.0] * 4)
    assert await _pending_freezes("checkout") == []


async def test_uc05_a_rejected_freeze_is_not_asked_again_straight_away(agent):
    slo = await _slo()
    await _cycles(agent, slo, [0.0] * 3)
    (request,) = await _pending_freezes("checkout")
    await approval_workflow.resolve(request.id, ApprovalDecision(approved=False, decided_by="ops"))

    await _cycles(agent, slo, [0.0] * 6)
    assert await _pending_freezes("checkout") == []


# --- EB-UC-06 Recovery detection -------------------------------------------------------------


async def test_uc06_recovery_lifts_the_freeze_and_reports_the_zone_change(agent):
    slo = await _slo()
    await _cycles(agent, slo, [0.0] * 3)
    (request,) = await _pending_freezes("checkout")
    await approval_workflow.resolve(request.id, ApprovalDecision(approved=True, decided_by="ops"))

    taken = await _cycles(agent, slo, [0.3])
    assert [a.action_type for a in taken if "freeze" in a.action_type] == ["lift_deployment_freeze"]
    assert await storage.get_active_deploy_freeze("checkout") is None
    assert _zone_events()[-1] == ("red", "yellow")


async def test_uc03_a_long_stay_in_a_zone_is_warned_about_again_after_a_day(agent):
    slo = await _slo()
    await _cycles(agent, slo, [0.4] * 2)
    warned = agent.memory.get("warned_checkout")
    a_day_ago = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
    await agent.memory.set("warned_checkout", {**warned, "at": a_day_ago})

    taken = await _cycles(agent, slo, [0.4] * 2)
    assert [a.action_type for a in taken].count("budget_warning") == 1


async def test_uc05_a_rejected_freeze_is_asked_again_after_the_reask_period(agent):
    agent.config = AgentConfig(policy="require-approval", params={"freeze_reask_hours": 0})
    slo = await _slo()
    await _cycles(agent, slo, [0.0] * 3)
    (request,) = await _pending_freezes("checkout")
    await approval_workflow.resolve(request.id, ApprovalDecision(approved=False, decided_by="ops"))

    await _cycles(agent, slo, [0.0] * 3)
    assert len(await _pending_freezes("checkout")) == 1
