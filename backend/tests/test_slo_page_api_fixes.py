"""What a person would act on from the SLO page's APIs: no number may mislead.

    latency history ──▶ the worst hour of every step, none unread
    retention ────────▶ covered_from, and past points over what's held, marked partial
    warm-up ──────────▶ a row's firing flag and the agent's alert say the same
    a quiet hour ─────▶ burn_rate null, in every reader
    a bad SLO row ────▶ refused at POST; a saved one blocks nobody and breaks no route
    ranges ───────────▶ from and to are what was counted; huge values are a 422
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents.error_budget import ErrorBudgetAgent
from agenttel_server.agents.error_budget.forecasting import (
    compute_recovery_scenario,
    compute_what_if_scenario,
    forecast_exhaustion,
    forecast_exhaustion_with_confidence,
)
from agenttel_server.agents.error_budget.portfolio import compute_portfolio_view
from agenttel_server.agents.error_budget.service_budgets import summarize
from agenttel_server.agents.llm_helpers import compact_services
from agenttel_server.agents.slo.correlation import correlate_incidents_with_budgets
from agenttel_server.agents.slo.reports import generate_compliance_report
from agenttel_server.api.slos import _measure_and_save
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentConfig, AgentStatus
from agenttel_server.models.service import Service
from agenttel_server.models.slo import (
    CompositeChildSli,
    CompositeSloDef,
    SloBudget,
    SloDefinition,
    SloType,
)
from agenttel_server.models.telemetry_store import RetentionSettings
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.slo.charts import budget_history
from agenttel_server.platform.slo.measure import measure_slos
from agenttel_server.platform.slo.reads import is_cut_short
from agenttel_server.platform.telemetry_store.series import HOUR, floor_to
from agenttel_server.platform.time_range import TimeRangeError, parse_time, parse_time_range
from tests.sli_traffic import write_history, write_traffic

SERVICE, OPERATION = "checkout", "POST /pay"
SIX_HOURS = timedelta(hours=6)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _ago(**delta) -> datetime:
    return _now() - timedelta(**delta)


async def _slo(slo_type: SloType = SloType.AVAILABILITY, target: float = 0.999, **extra) -> SloDefinition:
    slo = SloDefinition(
        id=str(uuid.uuid4()), name=f"{SERVICE}-{slo_type.value}", service_name=SERVICE,
        operation_name=OPERATION, slo_type=slo_type, target=target, **extra,
    )
    await storage.save_slo(slo)
    return slo


async def _old_service() -> None:
    await storage.save_service(Service(name=SERVICE, first_seen=_ago(days=400)))


def _at(point: dict) -> datetime:
    return datetime.fromisoformat(point["at"])


# --- 1. A latency SLO's history reads every hour of a step ---------------------------------------


async def test_a_latency_breach_between_step_boundaries_shows(client, memory_telemetry_store):
    """Five hours over the target that end an hour before a 6 h boundary: the old read took
    only the hour before each boundary, and the curve stayed at 100 %."""
    await _old_service()
    slo = await _slo(SloType.LATENCY, 300.0)
    boundary = floor_to(_now(), SIX_HOURS) - timedelta(days=2)
    for hour in range(1, 24 * 5):
        await write_traffic(
            memory_telemetry_store, SERVICE, OPERATION, requests=100, latency_ms=100.0,
            at=boundary + timedelta(days=2) - hour * HOUR + timedelta(minutes=5),
        )
    for hour in range(2, 7):  # the first five hours of the step ending at the boundary
        await write_traffic(
            memory_telemetry_store, SERVICE, OPERATION, requests=5000, latency_ms=2000.0,
            at=boundary - hour * HOUR + timedelta(minutes=10),
        )

    data = (await client.get(f"/api/slos/{slo.id}/budget-history")).json()["data"]

    points = {_at(p): p["budget_remaining"] for p in data["points"]}
    assert data["step_seconds"] == 6 * 3600
    assert points[boundary] == 0.0  # p99 far over twice the target, in the step's worst hour
    assert points[boundary + SIX_HOURS] == 1.0  # the next step is healthy again


async def test_a_latency_point_is_the_worst_hour_and_null_only_when_the_whole_step_is_quiet(
    client, memory_telemetry_store,
):
    await _old_service()
    slo = await _slo(SloType.LATENCY, 300.0)
    boundary = floor_to(_now(), SIX_HOURS) - timedelta(days=2)
    # One step: a mild hour (1.5x, half the budget left) and a healthy one. The step before: one healthy hour only.
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, latency_ms=450.0, at=boundary - 4 * HOUR)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, latency_ms=100.0, at=boundary - 1 * HOUR)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, latency_ms=100.0, at=boundary - 10 * HOUR)

    data = (await client.get(f"/api/slos/{slo.id}/budget-history")).json()["data"]

    points = {_at(p): p["budget_remaining"] for p in data["points"]}
    assert 0.3 < points[boundary] < 0.7
    assert points[boundary - SIX_HOURS] == 1.0
    assert points[boundary - 2 * SIX_HOURS] is None
    assert points[boundary + SIX_HOURS] is None


async def test_the_hours_after_the_last_boundary_are_read_too(memory_telemetry_store):
    """Between the last 6 h boundary and the hour before now, no boundary and no "as of
    now" read would see a breach: a point of its own covers those whole hours."""
    await _old_service()
    slo = await _slo(SloType.LATENCY, 300.0)
    boundary = floor_to(_now(), SIX_HOURS) - SIX_HOURS
    now = boundary + timedelta(hours=4, minutes=30)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, latency_ms=2000.0, at=boundary + timedelta(minutes=30))
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, latency_ms=100.0, at=now - timedelta(minutes=10))

    history = await budget_history(get_tenant_id(), slo, now)

    tail = history.points[-2]
    assert tail.at == boundary + 4 * HOUR
    assert tail.budget_remaining == 0.0
    assert history.points[-1].at == now
    assert history.points[-1].budget_remaining == 1.0


# --- 2. Retention -----------------------------------------------------------------------------------


async def _traffic_with_a_burst(store, days: int) -> None:
    hour = floor_to(_now(), HOUR)
    for ago in range(1, days * 24):
        await write_traffic(store, SERVICE, OPERATION, requests=1000, at=hour - ago * HOUR + timedelta(minutes=5))


async def test_past_points_are_over_whats_held_when_retention_took_part_of_their_window(client, memory_telemetry_store):
    await _old_service()
    slo = await _slo()
    await _traffic_with_a_burst(memory_telemetry_store, 6)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=500, at=_ago(days=10))
    await memory_telemetry_store.apply_retention(RetentionSettings(raw_days=7))
    await _measure_and_save(slo)

    budget = (await client.get(f"/api/slos/{slo.id}/budget")).json()["data"]["budget"]
    data = (await client.get(f"/api/slos/{slo.id}/budget-history")).json()["data"]

    assert data["covered_from"] is not None
    assert data["covered_from"] == budget["covered_from"]
    # Every past window starts before the 7 days the store holds: each says so. What's held
    # is healthy traffic, and the burst 10 days ago is gone from every figure.
    assert all(p["partial"] for p in data["points"])
    assert {p["budget_remaining"] for p in data["points"][:-1]} == {None, 1.0}
    # As of now: GET /budget's figure, over the history it says it covers.
    assert data["points"][-1]["budget_remaining"] == budget["budget_remaining"] == 1.0


async def test_only_the_points_whose_window_is_cut_short_are_marked(client, memory_telemetry_store):
    await _old_service()
    slo = await _slo()
    await _traffic_with_a_burst(memory_telemetry_store, 45)
    await memory_telemetry_store.apply_retention(RetentionSettings(raw_days=40))
    await _measure_and_save(slo)

    budget = (await client.get(f"/api/slos/{slo.id}/budget")).json()["data"]["budget"]
    data = (await client.get(f"/api/slos/{slo.id}/budget-history")).json()["data"]

    assert budget["covered_from"] is None  # the store holds today's whole window
    covered = datetime.fromisoformat(data["covered_from"])
    assert _ago(days=41) < covered < _ago(days=39)
    window = timedelta(days=30)
    for point in data["points"][:-1]:
        assert point["partial"] == is_cut_short(covered, _at(point) - window), point
        assert point["budget_remaining"] is not None, point
    assert any(p["partial"] for p in data["points"])
    assert not all(p["partial"] for p in data["points"][:-1])
    assert not data["points"][-1]["partial"]
    assert data["points"][-1]["budget_remaining"] == budget["budget_remaining"]


async def test_a_history_inside_the_stores_coverage_has_no_covered_from(client, memory_telemetry_store):
    await _old_service()
    slo = await _slo()
    await _traffic_with_a_burst(memory_telemetry_store, 2)
    await _measure_and_save(slo)

    data = (await client.get(f"/api/slos/{slo.id}/budget-history")).json()["data"]

    assert data["covered_from"] is None


async def test_a_latency_step_cut_short_by_retention_is_over_whats_held(client, memory_telemetry_store):
    await _old_service()
    slo = await _slo(SloType.LATENCY, 300.0)
    await _traffic_with_a_burst(memory_telemetry_store, 6)
    await memory_telemetry_store.apply_retention(RetentionSettings(raw_days=3))

    data = (await client.get(f"/api/slos/{slo.id}/budget-history")).json()["data"]

    covered = datetime.fromisoformat(data["covered_from"])
    step = timedelta(seconds=data["step_seconds"])
    for point in data["points"][:-2]:
        assert point["partial"] == is_cut_short(covered, _at(point) - step), point
        if _at(point) <= covered:
            assert point["budget_remaining"] is None, point  # nothing held in its step
        elif not point["partial"]:
            assert point["budget_remaining"] == 1.0, point
    # Unless the horizon is in its step's first hour, as it is just after midnight: under an hour lost isn't cut short.
    if is_cut_short(covered, floor_to(covered, step)):
        assert any(p["partial"] and p["budget_remaining"] is not None for p in data["points"][:-2])


async def test_the_series_says_when_retention_removed_part_of_the_range(client, memory_telemetry_store):
    slo = await _slo()
    await _traffic_with_a_burst(memory_telemetry_store, 5)
    await memory_telemetry_store.apply_retention(RetentionSettings(raw_days=7))

    old = (await client.get(f"/api/slos/{slo.id}/series", params={"from": "now-30d"})).json()["data"]
    recent = (await client.get(f"/api/slos/{slo.id}/series", params={"from": "now-6h"})).json()["data"]

    covered = datetime.fromisoformat(old["covered_from"])
    assert _ago(days=7, hours=2) < covered < _ago(days=6, hours=22)
    assert recent["covered_from"] is None


# --- 3. Warm-up: one rule for the flag and the action --------------------------------------------


@pytest.mark.parametrize(("first_seen_minutes", "fires", "warming"), [
    (10, False, True),  # ten minutes of a new service aren't an hour's burn
    (30, True, True),  # half an hour of a real outage: the fastest row fires early
    (120, True, True),  # the hour row is held, though the budget still warms up
    (24 * 60 * 30, True, False),
])
async def test_the_firing_flag_and_the_agents_alert_agree(
    client, memory_telemetry_store, heuristic_slo_agent, first_seen_minutes, fires, warming,
):
    await storage.save_service(Service(name=SERVICE, first_seen=_ago(minutes=first_seen_minutes)))
    slo = await _slo()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, at=_ago(minutes=first_seen_minutes - 1))
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=500, at=_ago(minutes=3))

    observations = await heuristic_slo_agent.observe()
    actions = await heuristic_slo_agent._decide_burn_rate_alerts(observations["budgets"])
    budget = (await client.get(f"/api/slos/{slo.id}/budget")).json()["data"]["budget"]

    assert budget["warming_up"] is warming
    assert any(row["firing"] for row in budget["burn_windows"]) is fires
    assert (budget["firing_alert"] is not None) is fires
    assert bool(actions) is fires
    assert all(a.action_type == "burn_rate_alert" for a in actions)


async def test_a_warming_budget_alerts_with_its_flag_in_the_action(memory_telemetry_store, heuristic_slo_agent):
    await storage.save_service(Service(name=SERVICE, first_seen=_ago(hours=2)))
    slo = await _slo()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, at=_ago(minutes=119))
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=500, at=_ago(minutes=3))

    status = (await measure_slos(get_tenant_id(), [slo]))[slo.id]

    assert status.budget.warming_up
    assert status.alerts
    actions = await heuristic_slo_agent._decide_burn_rate_alerts([{
        "slo_id": slo.id, "warming_up": True, "burn_rate": 500.0, "budget_remaining": 0.0,
        "burn_alerts": status.alerts,
    }])
    assert [a.params["warming_up"] for a in actions] == [True]


# --- 4. A quiet hour: burn_rate is null, in every reader -----------------------------------------


async def _quiet_budget(store) -> SloDefinition:
    """Requests 10 hours ago, 2 % errors, nothing in the last hour: an alert row's windows can still fire."""
    await _old_service()
    slo = await _slo()
    await write_traffic(store, SERVICE, OPERATION, requests=10_000, errors=200, at=_ago(hours=4))
    await _measure_and_save(slo)
    return slo


async def test_get_budget_reads_null_burn_when_the_last_hour_is_quiet(client, memory_telemetry_store):
    slo = await _quiet_budget(memory_telemetry_store)

    budget = (await client.get(f"/api/slos/{slo.id}/budget")).json()["data"]["budget"]

    assert budget["burn_rate"] is None
    assert budget["exhaustion_hours"] is None
    assert budget["budget_remaining"] == 0.0
    assert (await storage.get_slo_budget(slo.id)).burn_rate is None


async def test_no_data_budgets_have_null_burn(memory_telemetry_store):
    await _old_service()
    slo = await _slo()

    budget = await _measure_and_save(slo)

    assert not budget.has_data
    assert budget.burn_rate is None
    assert (await storage.get_slo_budget(slo.id)).burn_rate is None


async def test_a_latency_budget_with_requests_keeps_its_burn(memory_telemetry_store):
    await _old_service()
    slo = await _slo(SloType.LATENCY, 100.0)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=100, latency_ms=50.0, at=_ago(minutes=3))

    budget = await _measure_and_save(slo)

    assert budget.burn_rate is not None and budget.burn_rate < 1.0


async def test_a_real_alert_in_a_quiet_hour_runs_through_the_agent(memory_telemetry_store, heuristic_slo_agent):
    """The 72 h/6 h and 24 h/2 h rows can fire with nothing in the last hour: the alert
    has to say so, not crash on float(None) or say 0.0x."""
    slo = await _quiet_budget(memory_telemetry_store)
    await write_history(memory_telemetry_store)
    # 2 % errors is 20x at 99.9 %, inside the 72 h / 6 h row and with a quiet last hour.
    observations = await heuristic_slo_agent.observe()
    budgets = [b for b in observations["budgets"] if b["slo_id"] == slo.id]
    assert budgets[0]["burn_rate"] is None
    assert budgets[0]["burn_alerts"]

    actions = await heuristic_slo_agent._decide_burn_rate_alerts(budgets)
    assert len(actions) == 1
    assert actions[0].params["burn_rate"] is None

    executed = await heuristic_slo_agent.act(actions[0])

    assert executed.status == "executed"
    assert "None" not in executed.result and "0.0x" not in executed.result
    assert "no requests in the last hour" in executed.result
    await heuristic_slo_agent.learn([executed])


async def test_the_compliance_report_judges_a_quiet_slo_by_its_budget():
    budgets = [
        {"slo_id": "a", "slo_name": "a", "service": "s", "burn_rate": 0.5, "budget_remaining": 0.9},
        {"slo_id": "b", "slo_name": "b", "service": "s", "burn_rate": 3.0, "budget_remaining": 0.8},
        {"slo_id": "q", "slo_name": "q", "service": "s", "burn_rate": None, "budget_remaining": 0.1},
    ]
    from agenttel_server.agents.memory import AgentMemory

    report = await generate_compliance_report(AgentMemory("slo-agent-test"), budgets)

    assert report["total_slos"] == 3
    assert report["slos_meeting_target"] == 2
    assert report["service_breakdown"][0]["worst_burn_rate"] == 3.0
    quiet = next(r for r in report["top_risks"] if r["slo_id"] == "q")
    assert quiet["burn_rate"] is None


async def test_the_compliance_report_with_only_quiet_slos_has_no_worst_burn():
    from agenttel_server.agents.memory import AgentMemory

    report = await generate_compliance_report(AgentMemory("slo-agent-test"), [
        {"slo_id": "q", "slo_name": "q", "service": "s", "burn_rate": None, "budget_remaining": 0.1},
    ])

    assert report["total_slos"] == 1
    assert report["compliance_pct"] == 100.0  # budget left over its window
    assert report["service_breakdown"][0]["worst_burn_rate"] is None
    assert report["service_breakdown"][0]["compliance_pct"] == 100.0


def test_correlation_skips_a_quiet_budget():
    incident = {"id": "i", "service_name": "s", "detected_at": _ago(hours=1).isoformat()}
    budgets = [{"slo_id": "q", "service": "s", "burn_rate": None, "budget_remaining": 0.1}]

    assert correlate_incidents_with_budgets([incident], budgets) == []


def _definition(slo_id: str, service: str = "s") -> SloDefinition:
    return SloDefinition(id=slo_id, name=slo_id, service_name=service, slo_type=SloType.AVAILABILITY, target=0.999)


def test_a_service_budget_averages_only_the_burns_it_knows():
    slos = [_definition("a"), _definition("q")]
    budgets = {
        "a": SloBudget(slo_id="a", budget_remaining=0.9, burn_rate=2.0),
        "q": SloBudget(slo_id="q", budget_remaining=0.1, burn_rate=None),
    }

    sb = summarize(slos, budgets)["s"]

    assert (sb.max_burn_rate, sb.avg_burn_rate) == (2.0, 2.0)
    assert sb.tightest_slo_id == "q"
    assert sb.tightest_burn_rate is None


def test_a_service_with_only_quiet_slos_has_no_burn():
    sb = summarize([_definition("q")], {"q": SloBudget(slo_id="q", budget_remaining=0.1, burn_rate=None)})["s"]

    assert (sb.max_burn_rate, sb.avg_burn_rate, sb.tightest_burn_rate) == (None, None, None)


def test_forecasts_without_a_burn_say_so():
    forecast = forecast_exhaustion(0.5, None, 30)
    assert forecast["is_critical"] is False
    assert forecast["exhaustion_date"] is None
    assert "no requests in the last hour" in str(forecast["summary"]).lower()

    confident = forecast_exhaustion_with_confidence(0.5, None, 30)
    assert confident["burn_rate_current"] is None
    assert confident["hours_to_exhaustion"] is None

    scenario = compute_what_if_scenario(0.5, None, 0.01, target=0.999)
    assert scenario["burn_rate_delta"] is None
    assert scenario["projected_burn_rate"] == 10.0
    assert "None" not in str(scenario["summary"])

    recovery = compute_recovery_scenario(0.05, None, 0.15, 30)
    assert recovery["burn_rate_reduction_pct"] == 0.0


def test_compact_services_and_portfolio_take_a_null_burn():
    assert "\t-\t" in compact_services([{"service": "s", "zone": "red", "min_budget_remaining": 0.1, "max_burn_rate": None, "slo_count": 1}])

    view = compute_portfolio_view([
        {"service": "s", "tier": "critical", "budget_remaining": 0.1, "burn_rate": None, "zone": "red", "slo_count": 1},
    ])
    assert view["worst_services"][0]["burn_rate"] is None


@pytest.mark.parametrize("burn", [None, 0.0])
async def test_the_error_budget_agent_runs_on_a_quiet_budget(memory_telemetry_store, monkeypatch, burn):
    """A low budget with no burn to project. "Never runs out" used to be Infinity in the
    action's params, which Postgres refuses, and the cycle failed with the freeze unsaved."""

    def no_llm(*args, **kwargs):
        raise RuntimeError("no LLM in this test")

    monkeypatch.setattr("agenttel_server.agents.error_budget.agent.get_provider_for_scope", no_llm)
    await _old_service()
    slo = await _slo()
    await storage.save_slo_budget(SloBudget(slo_id=slo.id, budget_remaining=0.05, burn_rate=burn))
    agent = ErrorBudgetAgent()
    agent.status = AgentStatus.RUNNING
    agent.config = AgentConfig(policy="auto-approve")

    taken = []
    for _ in range(3):
        taken += await agent.run_cycle()

    budget_actions = [a for a in taken if a.params.get("service") == SERVICE]
    assert budget_actions
    for action in budget_actions:
        assert "None" not in action.description, action.description
        assert "None" not in str(action.result or ""), action.result


async def test_every_route_reading_a_budget_takes_a_null_burn(client, memory_telemetry_store, all_agents):
    slo = await _quiet_budget(memory_telemetry_store)
    await storage.save_slo_budget(SloBudget(slo_id=slo.id, budget_remaining=0.2, burn_rate=None))

    budget = (await client.get(f"/api/slos/{slo.id}/budget")).json()["data"]["budget"]
    assert budget["burn_rate"] is None

    for path in (
        "/api/slos", "/api/agents/slo-agent/insights", "/api/agents/error-budget-agent/insights",
        "/api/agents/insights", f"/api/error-budget/services/{SERVICE}/forecast", "/api/report",
    ):
        resp = await client.get(path)
        assert resp.status_code == 200, (path, resp.text[:200])

    slo_row = next(r for r in (await client.get("/api/agents/error-budget-agent/insights")).json()["data"]["service_budgets"]
                   if r["service"] == SERVICE)
    assert slo_row["max_burn_rate"] is None

    forecast = (await client.get(f"/api/error-budget/services/{SERVICE}/forecast")).json()["data"]
    assert forecast["burn_rate_current"] is None

    # What-if has no current rate to start from, so it needs an assumed one.
    assert (await client.post("/api/error-budget/what-if", json={"service": SERVICE})).status_code == 422
    scenario = (await client.post("/api/error-budget/what-if", json={"service": SERVICE, "assumed_error_rate": 0.01})).json()["data"]
    assert scenario["current_burn_rate"] is None
    assert scenario["current_error_rate"] is None
    assert scenario["burn_rate_delta"] is None


async def test_the_composite_budget_takes_a_null_burn():
    from agenttel_server.agents.slo.budget import compute_composite_budget

    composite = CompositeSloDef(
        id="c", name="composite", service_name="s",
        child_slis=[CompositeChildSli(slo_id="a", weight=0.5), CompositeChildSli(slo_id="q", weight=0.5)],
    )

    result = compute_composite_budget(composite, {
        "a": SloBudget(slo_id="a", budget_remaining=0.9, burn_rate=2.0),
        "q": SloBudget(slo_id="q", budget_remaining=0.1, burn_rate=None),
    })

    assert [c.burn_rate for c in result.child_budgets] == [2.0, None]


async def test_the_slo_agents_tools_take_a_null_burn():
    from agenttel_server.agents.error_budget.tools import ErrorBudgetEntry, ErrorBudgetStatusOutput
    from agenttel_server.agents.slo.tools import (
        ForecastBreachItem,
        ForecastBreachOutput,
        SLOBudgetItem,
        SLOBudgetStatusOutput,
    )

    slo_tool = SLOBudgetStatusOutput(service="s", budgets=[SLOBudgetItem(slo_name="q", budget_remaining=0.1, burn_rate=None)])
    synthesis = slo_tool.to_synthesis()
    assert "no requests in the last hour" in " ".join(synthesis.evidence)
    assert all(s.value is not None for s in synthesis.signals)

    eb_tool = ErrorBudgetStatusOutput(service="s", budgets=[ErrorBudgetEntry(slo_name="q", budget_remaining=0.1, burn_rate=None, zone="red")])
    synthesis = eb_tool.to_synthesis()
    assert "no requests in the last hour" in " ".join(synthesis.evidence)
    assert all(s.value is not None for s in synthesis.signals)

    ForecastBreachOutput(service="s", forecasts=[ForecastBreachItem(slo_name="q", burn_rate=None)]).to_synthesis()


# --- 5. Bad SLO rows ---------------------------------------------------------------------------------


@pytest.mark.parametrize("body", [
    {"window_days": 0}, {"window_days": -1}, {"window_days": 1}, {"window_days": 14}, {"window_days": 365},
    {"window_days": 1_000_000}, {"target": 1.0}, {"target": 0.0}, {"target": 5.0}, {"target": -1.0},
    {"slo_type": "latency", "target": 0.0}, {"slo_type": "latency", "target": -5.0},
    {"slo_type": "latency", "window_days": 500},
])
async def test_post_refuses_a_bad_slo(client, memory_telemetry_store, body):
    payload = {"name": "n", "service_name": SERVICE, "operation_name": OPERATION, "slo_type": "availability", "target": 0.999, **body}

    resp = await client.post("/api/slos", json=payload)

    assert resp.status_code == 422, resp.text


@pytest.mark.parametrize("body", [
    {"window_days": 7}, {"window_days": 28}, {"window_days": 30}, {"window_days": 90},
    {"target": 0.5}, {"slo_type": "latency", "target": 250.0},
])
async def test_post_takes_a_good_slo(client, memory_telemetry_store, body):
    payload = {"name": "n", "service_name": SERVICE, "operation_name": OPERATION, "slo_type": "availability", "target": 0.999, **body}

    assert (await client.post("/api/slos", json=payload)).status_code in (200, 201)


BAD_WINDOWS = [0, -1, 1_000_000, 2_147_483_647]


@pytest.mark.parametrize("window_days", BAD_WINDOWS)
async def test_a_saved_bad_window_blocks_no_other_slo(memory_telemetry_store, caplog, window_days):
    await _old_service()
    good = await _slo()
    bad = await _slo(window_days=window_days)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=5, at=_ago(minutes=3))

    with caplog.at_level(logging.WARNING):
        statuses = await measure_slos(get_tenant_id(), [good, bad])

    assert statuses[good.id].budget.has_data
    assert statuses[good.id].budget.budget_remaining == 0.0  # 0.5 % errors spends 99.9 %'s budget
    assert not statuses[bad.id].budget.has_data
    assert bad.id in caplog.text


async def test_a_failing_read_of_one_slo_blocks_no_other(memory_telemetry_store, monkeypatch, caplog):
    """Whatever goes wrong: the batch falls back to SLO by SLO, and only that SLO loses out."""
    from agenttel_server.platform.slo import measure

    await _old_service()
    good = await _slo()
    bad = await _slo()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=5, at=_ago(minutes=3))
    real = measure.read_slos

    async def fails_for_bad(tenant_id, slos, *args, **kwargs):
        if any(s.id == bad.id for s in slos):
            raise RuntimeError("cannot read this one")
        return await real(tenant_id, slos, *args, **kwargs)

    monkeypatch.setattr(measure, "read_slos", fails_for_bad)
    with caplog.at_level(logging.WARNING):
        statuses = await measure_slos(get_tenant_id(), [good, bad])

    assert statuses[good.id].budget.has_data
    assert bad.id not in statuses  # its last saved budget stays
    assert bad.id in caplog.text


async def test_a_failing_calculation_of_one_slo_blocks_no_other(memory_telemetry_store, monkeypatch, caplog):
    from agenttel_server.platform.slo import measure

    await _old_service()
    good = await _slo()
    bad = await _slo()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=5, at=_ago(minutes=3))
    real = measure.window_budget

    def fails_for_bad(slo, reading):
        if slo.id == bad.id:
            raise ZeroDivisionError("cannot compute this one")
        return real(slo, reading)

    monkeypatch.setattr(measure, "window_budget", fails_for_bad)
    with caplog.at_level(logging.WARNING):
        statuses = await measure_slos(get_tenant_id(), [good, bad])

    assert statuses[good.id].budget.has_data
    assert bad.id not in statuses  # its last saved budget stays
    assert bad.id in caplog.text


async def test_the_store_being_down_still_stops_the_whole_run(memory_telemetry_store):
    from agenttel_server.platform.telemetry_store import TelemetryStoreUnavailableError

    good = await _slo()
    memory_telemetry_store.available = False

    with pytest.raises(TelemetryStoreUnavailableError):
        await measure_slos(get_tenant_id(), [good])


@pytest.mark.parametrize("window_days", BAD_WINDOWS)
async def test_the_agent_keeps_measuring_past_a_bad_row(memory_telemetry_store, heuristic_slo_agent, window_days):
    await _old_service()
    good = await _slo()
    await _slo(window_days=window_days)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=900, at=_ago(minutes=3))

    await heuristic_slo_agent.observe()

    assert (await storage.get_slo_budget(good.id)).budget_remaining == 0.0


@pytest.mark.parametrize("extra", [
    {"window_days": 0}, {"window_days": -1}, {"window_days": 1_000_000}, {"window_days": 2_147_483_647},
    {"target": 1.0}, {"target": 5.0}, {"target": 0.0}, {"target": -1.0},
    {"slo_type": SloType.LATENCY, "target": 0.0}, {"slo_type": SloType.LATENCY, "target": -5.0},
    {"slo_type": SloType.LATENCY, "target": 300.0, "window_days": 500},
])
async def test_a_saved_bad_row_breaks_no_route(client, memory_telemetry_store, all_agents, extra):
    await _old_service()
    slo = await _slo(**extra)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=100, errors=5, at=_ago(minutes=3))
    await _measure_and_save(slo)

    budget = await client.get(f"/api/slos/{slo.id}/budget")
    assert budget.status_code == 200
    assert budget.json()["data"]["budget"] is None or budget.json()["data"]["budget"]["burn_rate"] is not None

    for path in (
        "series", "status-history", "status-history?period=7d", "correction-windows", "budget-history",
    ):
        resp = await client.get(f"/api/slos/{slo.id}/{path}")
        assert resp.status_code in (200, 422), (path, resp.status_code, resp.text[:200])

    for path in ("/api/slos", "/api/report", "/api/agents/slo-agent/insights", "/api/agents/error-budget-agent/insights"):
        resp = await client.get(path)
        assert resp.status_code == 200, (path, resp.status_code, resp.text[:200])


@pytest.mark.parametrize("slo_type", [SloType.AVAILABILITY, SloType.LATENCY])
@pytest.mark.parametrize("window_days", [14, 365])
async def test_a_saved_window_off_posts_list_keeps_working(client, memory_telemetry_store, slo_type, window_days):
    """POST no longer takes these, but they can be read, so saved rows carry on being measured."""
    await _old_service()
    slo = await _slo(slo_type, 0.999 if slo_type == SloType.AVAILABILITY else 300.0, window_days=window_days)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, at=_ago(minutes=3))

    budget = await _measure_and_save(slo)
    history = await client.get(f"/api/slos/{slo.id}/budget-history")

    assert budget.has_data
    assert history.status_code == 200
    assert history.json()["data"]["points"][-1]["budget_remaining"] == budget.budget_remaining


@pytest.mark.parametrize("window_days", BAD_WINDOWS)
async def test_the_history_of_a_bad_window_is_a_clean_422(client, memory_telemetry_store, window_days):
    slo = await _slo(window_days=window_days)

    resp = await client.get(f"/api/slos/{slo.id}/budget-history")

    assert resp.status_code == 422
    assert "window_days" in resp.json()["detail"]


async def test_a_bad_target_reads_null_not_a_number(client, memory_telemetry_store):
    await _old_service()
    for target in (1.0, 5.0, 0.0, -1.0):
        slo = await _slo(target=target)
        await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=100, errors=5, at=_ago(minutes=3))

        data = (await client.get(f"/api/slos/{slo.id}/budget-history")).json()["data"]

        assert {p["budget_remaining"] for p in data["points"]} == {None}, target


@pytest.mark.parametrize("window_days", BAD_WINDOWS)
async def test_patch_repairs_a_bad_row(client, memory_telemetry_store, window_days):
    await _old_service()
    slo = await _slo(window_days=window_days)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, at=_ago(minutes=3))

    resp = await client.patch(f"/api/slos/{slo.id}", json={"target": 0.99, "reason": "fix the window", "window_days": 30})

    assert resp.status_code == 200, resp.text
    assert (await storage.get_slo(slo.id)).window_days == 30
    assert (await storage.get_slo_budget(slo.id)).has_data
    assert (await client.get(f"/api/slos/{slo.id}/budget-history")).status_code == 200


# --- 6. Huge and very old range values ----------------------------------------------------------


@pytest.mark.parametrize("value", [
    "now-99999999999d", "now-99999999999999999999d", "now-3000000d", "now-" + "9" * 5000 + "d",
    "0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-14:00",
])
def test_parse_time_turns_overflow_into_a_range_error(value):
    with pytest.raises(TimeRangeError):
        parse_time(value, _now())


@pytest.mark.parametrize(("from_", "to"), [
    (None, "0001-01-01T00:00:00Z"),  # the default window before it is out of range
    (None, "now-3000000d"),
    ("now-99999999999d", None),
    ("0001-01-01T00:00:00+14:00", None),
    (None, "9999-12-31T23:59:59-14:00"),
])
def test_parse_time_range_turns_overflow_into_a_range_error(from_, to):
    with pytest.raises(TimeRangeError):
        parse_time_range(from_, to)


@pytest.mark.parametrize("params", [
    {"from": "now-99999999999d"}, {"to": "now-3000000d"}, {"to": "0001-01-01T00:00:00Z"},
    {"from": "0001-01-01T00:00:00+14:00"}, {"to": "9999-12-31T23:59:59-14:00"},
])
@pytest.mark.parametrize("path", ["series", "status-history"])
async def test_huge_values_are_a_422_on_the_routes(client, memory_telemetry_store, path, params):
    slo = await _slo()

    resp = await client.get(f"/api/slos/{slo.id}/{path}", params=params)

    assert resp.status_code == 422, resp.text


# --- 7. A rate that rounds up to the threshold ---------------------------------------------------


async def test_a_rate_just_under_the_threshold_doesnt_read_as_at_it(client, memory_telemetry_store):
    await _old_service()
    slo = await _slo()
    # 14.39996x: rounds to 14.4, the critical row's threshold, and that row isn't firing.
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=100_000_000, errors=1_439_996, at=_ago(minutes=2))
    await _measure_and_save(slo)

    budget = (await client.get(f"/api/slos/{slo.id}/budget")).json()["data"]["budget"]

    row = budget["burn_windows"][0]
    assert row["threshold"] == 14.4
    assert row["firing"] is False
    assert row["long_burn_rate"] < 14.4
    assert row["short_burn_rate"] < 14.4
    assert row["long_burn_rate"] == pytest.approx(14.4, abs=0.001)


async def test_a_firing_rows_rate_reads_at_or_over_its_threshold(client, memory_telemetry_store):
    await _old_service()
    slo = await _slo()
    await write_history(memory_telemetry_store)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=100_000, errors=1_440, at=_ago(minutes=2))
    await _measure_and_save(slo)

    budget = (await client.get(f"/api/slos/{slo.id}/budget")).json()["data"]["budget"]

    for row in budget["burn_windows"]:
        for rate in (row["long_burn_rate"], row["short_burn_rate"]):
            assert (rate >= row["threshold"]) is row["firing"], row


# --- 8. from and to are what was counted ------------------------------------------------------------


async def test_an_old_range_returns_the_hours_it_counted(client, memory_telemetry_store):
    slo = await _slo()
    hour = floor_to(_now(), HOUR) - timedelta(days=10)
    frm, to = hour - timedelta(hours=9, minutes=30), hour + timedelta(minutes=30)
    # One request before from and one after to, in the first and last counted hours.
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=100, errors=100, at=frm - timedelta(minutes=10))
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=100, errors=100, at=to + timedelta(minutes=10))

    data = (await client.get(f"/api/slos/{slo.id}/series", params={"from": frm.isoformat(), "to": to.isoformat()})).json()["data"]

    assert data["step_seconds"] == 3600
    counted_from, counted_to = datetime.fromisoformat(data["from"]), datetime.fromisoformat(data["to"])
    assert counted_from == floor_to(frm, HOUR)
    assert counted_to == floor_to(to, HOUR) + HOUR
    assert datetime.fromisoformat(data["buckets"][0]["start"]) == counted_from
    assert datetime.fromisoformat(data["buckets"][-1]["start"]) + HOUR == counted_to
    assert sum(b["total"] for b in data["buckets"]) == 200

    status = (await client.get(f"/api/slos/{slo.id}/status-history", params={"from": frm.isoformat(), "to": to.isoformat()})).json()["data"]
    assert datetime.fromisoformat(status["period_start"]) == counted_from
    assert datetime.fromisoformat(status["period_end"]) == counted_to


async def test_a_range_to_now_never_reports_a_time_past_now(client, memory_telemetry_store):
    slo = await _slo()

    before = _now()
    data = (await client.get(f"/api/slos/{slo.id}/series", params={"from": "now-30d"})).json()["data"]
    after = _now()

    assert before <= datetime.fromisoformat(data["to"]) <= after
    assert datetime.fromisoformat(data["from"]) == datetime.fromisoformat(data["buckets"][0]["start"])


async def test_a_recent_range_counts_from_its_first_bucket(client, memory_telemetry_store):
    slo = await _slo()
    hour = floor_to(_now(), HOUR)
    frm, to = hour - timedelta(hours=6, seconds=30), hour - timedelta(seconds=30)

    data = (await client.get(f"/api/slos/{slo.id}/series", params={"from": frm.isoformat(), "to": to.isoformat()})).json()["data"]

    assert datetime.fromisoformat(data["from"]) == datetime.fromisoformat(data["buckets"][0]["start"]) <= frm
    assert datetime.fromisoformat(data["to"]) == hour  # up to the whole minute it was read to


# --- 9. A merged segment's SLI comes from the summed counts ----------------------------------------


async def test_a_merged_segments_sli_weighs_its_requests(client, memory_telemetry_store):
    await _old_service()
    slo = await _slo()
    hour = floor_to(_now(), HOUR)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=100_000, errors=50_000, at=hour - 2 * HOUR + timedelta(minutes=1))
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=2, errors=2, at=hour - HOUR + timedelta(minutes=1))

    data = (await client.get(f"/api/slos/{slo.id}/status-history", params={"period": "7d"})).json()["data"]

    [segment] = [s for s in data["segments"] if s["status"] == "breached"]
    assert segment["avg_sli"] == 0.49999  # 50,000 of 100,002 good, not the slices' mean of 0.25


async def test_a_merged_latency_segment_keeps_the_mean_of_its_p99s(client, memory_telemetry_store):
    await _old_service()
    slo = await _slo(SloType.LATENCY, 100.0)
    hour = floor_to(_now(), HOUR)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=100_000, latency_ms=40.0, at=hour - 2 * HOUR + timedelta(minutes=1))
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=2, latency_ms=80.0, at=hour - HOUR + timedelta(minutes=1))

    data = (await client.get(f"/api/slos/{slo.id}/status-history", params={"period": "7d"})).json()["data"]

    [segment] = data["segments"]
    assert segment["avg_sli"] == pytest.approx(60.0, abs=4.0)


# --- 10. A new SLO is measured when created ----------------------------------------------------------


async def test_a_new_slo_reads_the_same_on_budget_and_history(client, memory_telemetry_store):
    await _old_service()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=100, errors=50, at=_ago(minutes=3))

    created = (await client.post("/api/slos", json={
        "name": "n", "service_name": SERVICE, "operation_name": OPERATION, "slo_type": "availability", "target": 0.999,
    })).json()["data"]

    budget = (await client.get(f"/api/slos/{created['id']}/budget")).json()["data"]["budget"]
    history = (await client.get(f"/api/slos/{created['id']}/budget-history")).json()["data"]
    assert budget is not None
    assert budget["budget_remaining"] == history["points"][-1]["budget_remaining"] == 0.0


async def test_a_new_slo_is_saved_even_when_the_store_is_down(client, memory_telemetry_store):
    memory_telemetry_store.available = False

    resp = await client.post("/api/slos", json={
        "name": "n", "service_name": SERVICE, "operation_name": OPERATION, "slo_type": "availability", "target": 0.999,
    })

    assert resp.status_code in (200, 201)
    assert await storage.get_slo(resp.json()["data"]["id"]) is not None


# --- 11. The range limit allows for the clock -------------------------------------------------------


@pytest.mark.parametrize("path", ["series", "status-history"])
async def test_an_iso_from_exactly_90_days_back_is_accepted(client, memory_telemetry_store, path):
    slo = await _slo()

    resp = await client.get(f"/api/slos/{slo.id}/{path}", params={"from": _ago(days=90).isoformat()})

    assert resp.status_code == 200, resp.text


def test_the_range_limit_still_refuses_a_longer_range():
    now = _now()
    assert parse_time_range((now - timedelta(days=90, seconds=30)).isoformat(), None, now=now)
    with pytest.raises(TimeRangeError):
        parse_time_range((now - timedelta(days=90, minutes=2)).isoformat(), None, now=now)
