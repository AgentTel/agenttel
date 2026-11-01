"""A burn alert fires once per long window, across restarts too (#107).

The dedup key (alert_fired_<slo>_<severity>) is agent memory, which lives in
Postgres since runtime PR b1a; before, a restart forgot it and the same alert
fired again within minutes.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents import base as base_module
from agenttel_server.agents.slo import agent as slo_agent_module
from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.models.agent import AgentConfig
from agenttel_server.models.slo import SloType
from agenttel_server.platform.slo.measure import ALERT_WINDOWS
from agenttel_server.platform.slo.windows import (
    BurnAlertWindow,
    Counts,
    burn_alerts,
    needed_windows,
)
from tests.sli_traffic import OPERATION, SERVICE, restarted, save_slo, seed_operation, write_traffic


async def _burning(store) -> None:
    """2 % errors all hour against 0.1 % allowed: a 20x burn, a critical page."""
    now = datetime.now(timezone.utc)
    for minutes in range(1, 60, 4):
        await write_traffic(store, SERVICE, OPERATION, requests=1000, errors=20, at=now - timedelta(minutes=minutes))


def _alerts(actions) -> list:
    return [a for a in actions if a.action_type == "burn_rate_alert"]


async def test_an_alert_fires_once_per_long_window(heuristic_slo_agent, memory_telemetry_store):
    agent = heuristic_slo_agent
    await seed_operation()
    await save_slo(SloType.AVAILABILITY, 0.999)
    await _burning(memory_telemetry_store)

    first = _alerts(await agent.run_cycle())
    again = _alerts(await agent.run_cycle())
    after_restart = _alerts(await restarted(agent).run_cycle())

    assert [a.params["severity"] for a in first] == ["critical"]
    assert first[0].status == "executed"
    assert again == [] and after_restart == []


async def test_it_fires_again_once_the_long_window_has_passed(heuristic_slo_agent, memory_telemetry_store):
    agent = heuristic_slo_agent
    await seed_operation()
    slo = await save_slo(SloType.AVAILABILITY, 0.999)
    await _burning(memory_telemetry_store)
    assert _alerts(await agent.run_cycle())

    # The critical row's long window is 1 hour.
    await agent.memory.set(
        f"alert_fired_{slo.id}_critical", (datetime.now(timezone.utc) - timedelta(minutes=61)).isoformat(),
    )

    assert [a.params["severity"] for a in _alerts(await agent.run_cycle())] == ["critical"]


# --- One outage, one page: a fired severity holds back the rows below it ---

CRITICAL, HIGH, MEDIUM_24H, MEDIUM_72H = ALERT_WINDOWS
T0 = datetime(2026, 3, 2, 12, 0, tzinfo=timezone.utc)
OUTAGE_MINUTES = 10
REQUESTS_PER_MINUTE = 100.0


@pytest.fixture
def clock(monkeypatch):
    """The agent's clock, moved by the test: ``clock.at = ...``."""

    class Clock(datetime):
        at = T0

        @classmethod
        def now(cls, tz=None):
            return Clock.at

    monkeypatch.setattr(slo_agent_module, "datetime", Clock)
    monkeypatch.setattr(base_module, "datetime", Clock)
    return Clock


def _counts_after_outage(minute: int) -> dict[timedelta, Counts]:
    """Every window at T+minute of a total outage in the first OUTAGE_MINUTES, 100 req/min."""
    counts = {}
    for window in needed_windows(ALERT_WINDOWS):
        size = window.total_seconds() / 60
        in_outage = max(0.0, min(minute, OUTAGE_MINUTES) - max(minute - size, 0.0))
        counts[window] = Counts(total=size * REQUESTS_PER_MINUTE, errors=in_outage * REQUESTS_PER_MINUTE)
    return counts


def _budget(alerts: list[dict], slo_id: str = "slo-1") -> dict:
    return {
        "slo_id": slo_id, "slo_name": slo_id, "service": f"svc-{slo_id}", "operation": "POST /pay",
        "burn_rate": 30.0, "budget_remaining": 0.8, "burn_alerts": alerts,
    }


def _row_alert(row: BurnAlertWindow) -> dict:
    """An alert from one row of the table, burning just over its threshold."""
    return {
        "severity": row.severity, "threshold": row.threshold,
        "long_window_hours": row.long.total_seconds() / 3600,
        "short_window_minutes": row.short.total_seconds() / 60,
        "long_burn_rate": row.threshold, "short_burn_rate": row.threshold,
    }


def _acting_agent() -> SloAgent:
    agent = SloAgent()
    agent.config = AgentConfig(policy="auto-approve")
    return agent


async def _decided(agent: SloAgent, row: BurnAlertWindow, slo_id: str = "slo-1") -> list[str]:
    return [a.params["severity"] for a in await agent._decide_burn_rate_alerts([_budget([_row_alert(row)], slo_id)])]


def test_the_worked_outage_clears_row_by_row():
    """What the next test relies on: without a hold-back, each of these would page."""
    severities = {
        minute: [a["severity"] for a in burn_alerts(_counts_after_outage(minute), 0.999, ALERT_WINDOWS)]
        for minute in (1, 16, 41, 131)
    }
    assert severities[1][0] == "critical"
    assert severities[16][0] == "high"
    assert severities[41][0] == "medium"
    assert severities[131] == ["medium"]


async def test_one_outage_is_one_page(clock):
    """A 10-minute total outage on a 99.9 % SLO: critical fires at T+1, and nothing after as
    each faster window clears (high would fire at T+15, medium at T+40)."""
    agent = _acting_agent()
    pages = []
    for minute in range(1, 8 * 60):
        clock.at = T0 + timedelta(minutes=minute)
        alerts = burn_alerts(_counts_after_outage(minute), 0.999, ALERT_WINDOWS)
        pages += [(minute, a.params["severity"]) for a in await agent._decide_burn_rate_alerts([_budget(alerts)])]

    assert pages == [(1, "critical")]


@pytest.mark.parametrize("fired_first, later", [
    (MEDIUM_72H, [HIGH, CRITICAL]),
    (MEDIUM_24H, [HIGH, CRITICAL]),
    (HIGH, [CRITICAL]),
])
async def test_a_higher_severity_still_fires_after_a_lower_one(clock, fired_first, later):
    agent = _acting_agent()
    assert await _decided(agent, fired_first) == [fired_first.severity]
    for row in later:
        clock.at += timedelta(minutes=10)
        assert await _decided(agent, row) == [row.severity]


@pytest.mark.parametrize("row", [HIGH, MEDIUM_24H, MEDIUM_72H])
async def test_a_lower_row_is_held_back_for_its_own_long_window(clock, row):
    agent = _acting_agent()
    assert await _decided(agent, CRITICAL) == ["critical"]

    clock.at = T0 + row.long - timedelta(minutes=1)
    assert await _decided(agent, row) == []

    clock.at = T0 + row.long + timedelta(minutes=1)
    assert await _decided(agent, row) == [row.severity]


async def test_the_row_above_also_holds_back_the_rows_below_it(clock):
    agent = _acting_agent()
    assert await _decided(agent, HIGH) == ["high"]

    clock.at = T0 + MEDIUM_24H.long - timedelta(minutes=1)
    assert await _decided(agent, MEDIUM_24H) == []


async def test_a_page_for_one_slo_holds_back_no_other_slo(clock):
    agent = _acting_agent()
    assert await _decided(agent, CRITICAL, "slo-1") == ["critical"]

    clock.at += timedelta(minutes=16)
    assert await _decided(agent, HIGH, "slo-2") == ["high"]
