"""SLO and Error Budget reports: at most once an hour, or at once when something changed.

    nothing changed, under an hour since the last report ──▶ no report
    an hour since the last report ──────────────────────────▶ report (same content)
    a new SLO, a breach (budget gone), a budget zone change ──▶ report at once

Both agents reported every 10 loops (about 5 minutes), flooding the activity feed.
The clock is ``report_cadence.utcnow``, replaced here by a fake one.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents import report_cadence
from agenttel_server.agents.error_budget import ErrorBudgetAgent
from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.models.events import AgentEvent, EventType


class FakeClock:
    def __init__(self) -> None:
        self.now = datetime(2026, 10, 27, 12, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta) -> None:
        self.now += timedelta(**delta)


@pytest.fixture
def clock(monkeypatch) -> FakeClock:
    fake = FakeClock()
    monkeypatch.setattr(report_cadence, "utcnow", fake)
    return fake


def _budget(slo_id: str, remaining: float = 0.8, **extra) -> dict:
    return {
        "slo_id": slo_id, "slo_name": slo_id, "service": "checkout", "operation": "POST /pay",
        "slo_type": "availability", "target": 0.999, "budget_remaining": remaining,
        "burn_rate": 0.3, "budget_minutes_remaining": 30.0, **extra,
    }


async def _slo_reports(agent: SloAgent, budgets: list[dict]) -> int:
    return len([a for a in await agent._decide_compliance_report(budgets) if a.action_type == "generate_slo_report"])


# --- SLO agent --------------------------------------------------------------------------------------


async def test_slo_report_at_most_hourly(clock):
    agent = SloAgent()
    budgets = [_budget("a"), _budget("b")]

    assert await _slo_reports(agent, budgets) == 1
    for _ in range(59):
        clock.advance(minutes=1)
        assert await _slo_reports(agent, budgets) == 0
    clock.advance(minutes=1)
    assert await _slo_reports(agent, budgets) == 1


async def test_slo_report_content_is_unchanged(clock):
    [action] = await SloAgent()._decide_compliance_report([_budget("a"), _budget("b", burn_rate=2.0)])
    report = action.params["report"]
    assert report["total_slos"] == 2 and report["slos_meeting_target"] == 1
    assert action.description == "SLO Compliance Report: 1/2 SLOs meeting target (50.0%)"


async def test_a_new_slo_reports_at_once(clock):
    agent = SloAgent()
    await _slo_reports(agent, [_budget("a")])
    clock.advance(minutes=5)

    assert await _slo_reports(agent, [_budget("a"), _budget("b")]) == 1


async def test_a_breach_reports_at_once(clock):
    agent = SloAgent()
    await _slo_reports(agent, [_budget("a")])
    clock.advance(minutes=5)

    assert await _slo_reports(agent, [_budget("a", remaining=0.0)]) == 1
    clock.advance(minutes=5)
    assert await _slo_reports(agent, [_budget("a", remaining=0.0)]) == 0  # still breached: nothing new


async def test_a_warming_up_budget_at_zero_is_not_a_breach(clock):
    agent = SloAgent()
    await _slo_reports(agent, [_budget("a")])
    clock.advance(minutes=5)

    assert await _slo_reports(agent, [_budget("a", remaining=0.0, warming_up=True)]) == 0


async def test_a_budget_zone_change_reports_at_once(clock):
    agent = SloAgent()
    budgets = [_budget("a")]
    await _slo_reports(agent, budgets)
    clock.advance(minutes=5)

    await agent._on_budget_zone_changed(AgentEvent(
        event_type=EventType.BUDGET_ZONE_CHANGED, source_agent="error-budget-agent",
        data={"service": "checkout", "from_zone": "green", "to_zone": "yellow"},
    ))

    assert await _slo_reports(agent, budgets) == 1


async def test_the_last_report_survives_a_restart(clock):
    agent = SloAgent()
    budgets = [_budget("a")]
    await _slo_reports(agent, budgets)
    clock.advance(minutes=10)

    restarted = SloAgent()
    await restarted.memory.load()  # what a new process reads from Postgres

    assert await _slo_reports(restarted, budgets) == 0


# --- Error Budget agent -----------------------------------------------------------------------------


def _analysis(zone: str = "green", slos: list[str] | None = None, breached: list[str] | None = None) -> dict:
    return {
        "service_assessments": [{
            "service": "checkout", "zone": zone, "min_budget_remaining": 0.7, "max_burn_rate": 0.2,
            "needs_freeze": False, "can_lift_freeze": False,
            "deployment_recommendation": "Deploy freely", "reasoning": "Healthy",
        }],
        "reallocation_recommendations": [],
        "active_freezes": [],
        "overall_summary": "Analyzed 1 services: 1 green, 0 yellow, 0 orange, 0 red.",
        "report_slos": {"measured": slos or ["a"], "breached": breached or []},
    }


async def _budget_reports(agent: ErrorBudgetAgent, analysis: dict) -> int:
    return len([a for a in await agent.decide(analysis) if a.action_type == "generate_budget_report"])


async def test_budget_report_at_most_hourly(clock):
    agent = ErrorBudgetAgent()

    assert await _budget_reports(agent, _analysis()) == 1
    clock.advance(minutes=30)
    assert await _budget_reports(agent, _analysis()) == 0
    clock.advance(minutes=30)
    assert await _budget_reports(agent, _analysis()) == 1


@pytest.mark.parametrize("changed", [
    _analysis(zone="yellow"),  # a zone change
    _analysis(slos=["a", "b"]),  # a new SLO
    _analysis(breached=["a"]),  # a breach
])
async def test_budget_report_at_once_when_something_changed(clock, changed):
    agent = ErrorBudgetAgent()
    await _budget_reports(agent, _analysis())
    clock.advance(minutes=5)

    assert await _budget_reports(agent, changed) == 1
