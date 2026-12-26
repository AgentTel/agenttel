"""A burn alert fires once per long window, across restarts too.

The dedup key (alert_fired_<slo>_<severity>) is agent memory, which lives in
Postgres, so a restart doesn't forget it and fire the same alert again
within minutes.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from ulid import ULID

from agenttel_server.agents import base as base_module
from agenttel_server.agents.slo import agent as slo_agent_module
from agenttel_server.agents.slo import alert_delivery
from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.agents.slo.handlers import execute_burn_rate_alert
from agenttel_server.models.agent import AgentAction, AgentConfig
from agenttel_server.models.slo import SloType
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.gate_scope import in_the_gate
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
    monkeypatch.setattr(alert_delivery, "datetime", Clock)
    monkeypatch.setattr(base_module, "datetime", Clock)
    return Clock


def _counts_after_outage(minute: int) -> dict[timedelta, Counts]:
    """Every window at T+minute of a total outage in the first OUTAGE_MINUTES, 100 req/min."""
    counts = {}
    for window in needed_windows(ALERT_WINDOWS):
        size = window.total_seconds() / 60
        in_outage = max(0.0, min(minute, OUTAGE_MINUTES) - max(minute - size, 0.0))
        counts[window] = Counts(total=size * REQUESTS_PER_MINUTE, bad=in_outage * REQUESTS_PER_MINUTE)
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
    return await _raised(agent, _budget([_row_alert(row)], slo_id))


async def _raised(agent: SloAgent, budget: dict) -> list[str]:
    """The severities of the alerts a cycle raises: an alert is stamped as it goes out."""
    decided = await agent._decide_burn_rate_alerts([budget])
    return [action.params["severity"] for action in await agent.act_on_decided(decided)]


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
        pages += [(minute, severity) for severity in await _raised(agent, _budget(alerts))]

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


# --- active_alerts holds one entry per (SLO, severity) ---


def _alert_action(slo_id: str, severity: str = "critical", burn_rate: float = 20.0) -> AgentAction:
    return AgentAction(
        id=str(ULID()), agent_id="slo-agent", action_type="burn_rate_alert", description="burning",
        params={
            "slo_id": slo_id, "slo_name": slo_id, "service": "checkout", "operation": "POST /pay",
            "severity": severity, "burn_rate": burn_rate, "budget_remaining": 0.5,
        },
        tenant_id=get_tenant_id(),
    )


async def test_an_alert_that_fires_again_replaces_its_entry():
    agent = _acting_agent()
    for burn_rate in (20.0, 21.0, 22.0):
        with in_the_gate("slo-agent"):
            await execute_burn_rate_alert(agent.id, agent.memory, _alert_action("slo-1", burn_rate=burn_rate))

    [active] = agent.memory.get("active_alerts")
    assert active["burn_rate"] == 22.0  # the newest


async def test_an_entry_is_per_slo_and_severity():
    agent = _acting_agent()
    for slo_id, severity in [("slo-1", "critical"), ("slo-1", "high"), ("slo-2", "critical"), ("slo-1", "critical")]:
        with in_the_gate("slo-agent"):
            await execute_burn_rate_alert(agent.id, agent.memory, _alert_action(slo_id, severity))

    assert [(a["slo_id"], a["severity"]) for a in agent.memory.get("active_alerts")] == [
        ("slo-1", "high"), ("slo-2", "critical"), ("slo-1", "critical"),  # the one that fired last, last
    ]


async def test_one_slo_firing_for_hours_doesnt_push_out_the_others():
    agent = _acting_agent()
    for i in range(49):
        with in_the_gate("slo-agent"):
            await execute_burn_rate_alert(agent.id, agent.memory, _alert_action(f"other-{i}"))
    for _ in range(5):
        with in_the_gate("slo-agent"):
            await execute_burn_rate_alert(agent.id, agent.memory, _alert_action("slo-1"))

    active = {a["slo_id"] for a in agent.memory.get("active_alerts")}
    assert active == {"slo-1"} | {f"other-{i}" for i in range(49)}


async def test_the_list_keeps_the_newest_past_its_cap():
    agent = _acting_agent()
    for i in range(55):
        with in_the_gate("slo-agent"):
            await execute_burn_rate_alert(agent.id, agent.memory, _alert_action(f"slo-{i}"))

    assert [a["slo_id"] for a in agent.memory.get("active_alerts")] == [f"slo-{i}" for i in range(5, 55)]


async def test_a_list_saved_with_duplicates_loses_them_when_the_alert_fires_again():
    agent = _acting_agent()
    old = {"slo_id": "slo-1", "severity": "critical", "burn_rate": 1.0}
    await agent.memory.set("active_alerts", [old, "not an alert", old])

    with in_the_gate("slo-agent"):
        await execute_burn_rate_alert(agent.id, agent.memory, _alert_action("slo-1"))

    active = agent.memory.get("active_alerts")
    assert active[0] == "not an alert"
    assert [a["burn_rate"] for a in active[1:]] == [20.0]


async def test_an_action_of_many_slos_makes_one_entry_each():
    agent = _acting_agent()
    action = _alert_action("slo-1")
    action.params["slos"] = [dict(action.params), {**action.params, "slo_id": "slo-2"}]

    for _ in range(2):
        with in_the_gate("slo-agent"):
            await execute_burn_rate_alert(agent.id, agent.memory, action)

    assert [a["slo_id"] for a in agent.memory.get("active_alerts")] == ["slo-1", "slo-2"]
