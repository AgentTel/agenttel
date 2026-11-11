"""Error Budget agent QA: six use cases, from budget tracking to recovery.

Each test seeds SLO budgets, runs real agent cycles on the heuristic path (no
LLM), and checks what a user would see: zone events, warnings, freeze
proposals, approvals and freezes.

    seeded SLO budget ──▶ observe ──▶ zone per service ──▶ decide
        ├─ zone changed ─────────▶ BUDGET_ZONE_CHANGED (from_zone → to_zone)
        ├─ yellow / orange ──────▶ budget_warning (on entering the zone)
        ├─ red, sustained ───────▶ enforce_deployment_freeze ──▶ approval (require-approval)
        └─ frozen, recovered ────▶ lift_deployment_freeze

The window's edge tests measure the budget from spans each cycle, on a clock the test moves, with
the store's own clock a few ms after the agent's.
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
from agenttel_server.platform.telemetry_store.series import HOUR, MINUTE, floor_to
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


# --- Per-SLO budget tracking -------------------------------------------------------------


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


# --- Burn rate computation -----------------------------------------------------------------


async def test_uc02_burn_rate_is_error_rate_over_allowed_error_rate(memory_telemetry_store):
    await _slo()
    await write_history(memory_telemetry_store, "checkout", "")
    await write_traffic(memory_telemetry_store, "checkout", "", requests=10_000, errors=20)  # 0.2% in the last hour

    budget = (await ErrorBudgetAgent().observe())["budgets"][0]

    assert budget["burn_rate"] == pytest.approx(2.0)  # 0.2% against 0.1% allowed


# --- Zone change events ---------------------------------------------------------------------


async def test_uc03_zone_changes_publish_one_event_each(agent):
    slo = await _slo()
    await _cycles(agent, slo, [0.8, 0.8, 0.4, 0.4, 0.4, 0.2, 0.2, 0.8])
    assert _zone_events() == [("green", "yellow"), ("yellow", "orange"), ("orange", "green")]


async def test_uc03_a_warning_is_issued_once_per_zone_not_every_cycle(agent):
    slo = await _slo()
    taken = await _cycles(agent, slo, [0.4] * 8)
    warnings = [a for a in taken if a.action_type == "budget_warning"]
    assert len(warnings) == 1, [a.description for a in warnings]


# --- SLO Agent coordination -------------------------------------------------------------------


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


# --- Budget exhaustion handling ----------------------------------------------------------------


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


# --- Recovery detection ----------------------------------------------------------------------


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


# --- The window's edge (EB-UC-01) ------------------------------------------------------------------


class _Clock:
    """The time the agent measures budgets as of, which the test moves."""

    def __init__(self, at: datetime) -> None:
        self.at = at


@pytest.fixture
def clocks(monkeypatch):
    """The agent's clock, half past an hour ago, and an in-memory store whose own clock runs 5 ms after
    it, as a store's does when it reads the time after the agent did. The agent measures every cycle."""
    from agenttel_server.platform.slo import measure
    from agenttel_server.platform.telemetry_store import telemetry_store
    from agenttel_server.platform.telemetry_store.memory import MemoryTelemetryStore

    # Mid-hour: a window read in whole hours would count failures minutes past its edge.
    clock = _Clock(floor_to(datetime.now(timezone.utc), HOUR) - timedelta(minutes=30) + timedelta(seconds=15))

    class AgentClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.at

    monkeypatch.setattr(measure, "datetime", AgentClock)
    monkeypatch.setattr("agenttel_server.agents.error_budget.agent.BUDGET_MAX_AGE", timedelta(0))
    store = MemoryTelemetryStore(now=lambda: clock.at + timedelta(milliseconds=5))
    previous = telemetry_store.backend
    telemetry_store.set_backend(store)
    yield clock, store
    telemetry_store.set_backend(previous)


async def _seven_day_slo() -> SloDefinition:
    slo = SloDefinition(
        id=str(uuid.uuid4()), name="checkout-availability", service_name="checkout",
        slo_type=SloType.AVAILABILITY, target=0.999, window_days=7,
        created_at=datetime.now(timezone.utc) - timedelta(days=30),
    )
    await storage.save_slo(slo)
    return slo


async def _run(agent: ErrorBudgetAgent, slo: SloDefinition, cycles: int) -> float:
    """The budget the agent measured on its last of ``cycles`` cycles."""
    for _ in range(cycles):
        await agent.run_cycle()
    return (await storage.get_slo_budget(slo.id)).budget_remaining


async def test_uc01_failures_just_past_a_7_day_window_leave_the_budget_zone_and_freeze_alone(agent, clocks):
    """2,000 failures 2 minutes older than the window. Read in whole hours, they spent the whole
    budget, turned the service red and asked for a freeze."""
    clock, store = clocks
    slo = await _seven_day_slo()
    await write_traffic(store, "checkout", "", requests=100_000, at=clock.at - timedelta(days=3))
    await write_traffic(store, "checkout", "", requests=2_000, errors=2_000, at=clock.at - timedelta(days=7, minutes=2))

    assert await _run(agent, slo, 3) == 1.0
    assert _zone_events() == []
    assert await _pending_freezes("checkout") == []


async def test_uc01_failures_just_inside_a_7_day_window_leave_within_a_minute_of_turning_7_days_old(agent, clocks):
    """The same failures 30 s inside the window spend the budget and ask for a freeze. A minute after
    they turn 7 days old they have left it, and the request closes: not at the next whole hour."""
    clock, store = clocks
    slo = await _seven_day_slo()
    await write_traffic(store, "checkout", "", requests=100_000, at=clock.at - timedelta(days=3))
    failed_at = clock.at - timedelta(days=7) + timedelta(seconds=30)
    await write_traffic(store, "checkout", "", requests=2_000, errors=2_000, at=failed_at)

    assert await _run(agent, slo, 3) == 0.0
    assert len(await _pending_freezes("checkout")) == 1

    clock.at = failed_at + timedelta(days=7) - timedelta(seconds=1)  # not 7 days old yet
    assert await _run(agent, slo, 1) == 0.0

    clock.at = failed_at + timedelta(days=7) + MINUTE
    assert await _run(agent, slo, 1) == 1.0
    assert await _pending_freezes("checkout") == []
    assert _zone_events()[-1] == ("red", "green")

