"""What it takes for an SLO's figures to page, freeze or read as measured.

    an SLO's own history ─▶ coverage and warm-up come from the SLO key's first request, not
                            the service's: a new operation on an old service is new
    too few requests ────▶ one failed request can't fire a row or freeze a service
    a real outage early ─▶ the fast row fires on 15 minutes held at high volume
    a p99 ───────────────▶ read from the most recent traffic, for 72 hours at most; a quiet
                            hour's p99 sets no zone and no freeze; a batch and a single read agree
    one SLO can't be read ▶ the others are measured, it reads stale, never healthy
    corrections ─────────▶ merged before subtracting; two at once can't both be saved;
                            every budget and burn figure removes them
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents.error_budget import ErrorBudgetAgent
from agenttel_server.agents.error_budget.service_budgets import service_burn_history
from agenttel_server.agents.slo.agent import _target_for_baseline
from agenttel_server.agents.slo.reports import generate_compliance_report
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentConfig, AgentStatus
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import SloBudget, SloDefinition, SloType
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.slo.measure import measure_slos
from agenttel_server.platform.slo.reads import budget_series
from agenttel_server.platform.telemetry_store import (
    TelemetryQueryLimitError,
    TelemetryStoreUnavailableError,
)
from agenttel_server.platform.telemetry_store.postgres import PostgresTelemetryStore
from agenttel_server.platform.telemetry_store.series import HOUR, floor_to
from tests.sli_traffic import OPERATION, SERVICE, write_traffic


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _ago(**delta) -> datetime:
    return _now() - timedelta(**delta)


async def _service(first_seen: datetime, name: str = SERVICE) -> None:
    await storage.save_service(Service(name=name, first_seen=first_seen, last_seen=_now()))
    await storage.save_operation(Operation(name=OPERATION, service_name=name, last_seen=_now()))


async def _slo(
    slo_type: SloType = SloType.AVAILABILITY, target: float = 0.999, *, window_days: int = 30,
    service: str = SERVICE, operation: str | None = OPERATION, name: str | None = None,
) -> SloDefinition:
    slo = SloDefinition(
        id=str(uuid.uuid4()), name=name or f"{service} {operation} {slo_type.value}", service_name=service,
        operation_name=operation, slo_type=slo_type, target=target, window_days=window_days,
    )
    await storage.save_slo(slo)
    return slo


async def _established(store, service: str = SERVICE, operation: str = OPERATION) -> None:
    """Days of history for an operation, far too good to matter to its budget."""
    await write_traffic(store, service, operation, requests=5_000_000, at=_ago(days=5))


async def _measure(slo: SloDefinition, at: datetime | None = None):
    return (await measure_slos(get_tenant_id(), [slo], at))[slo.id]


def _error_budget_agent() -> ErrorBudgetAgent:
    agent = ErrorBudgetAgent()
    agent.status = AgentStatus.RUNNING
    agent.config = AgentConfig(policy="auto-approve")
    return agent


async def _freezes(agent: ErrorBudgetAgent, cycles: int = 3) -> list[str]:
    done: list[str] = []
    for _ in range(cycles):
        done += [a.action_type for a in await agent.run_cycle() if a.action_type == "enforce_deployment_freeze"]
    return done


def _alerts(actions) -> list:
    return [a for a in actions if a.action_type == "burn_rate_alert"]


# --- an SLO's own history -----------------------------------------------------------------


async def test_a_new_operation_on_an_old_service_is_new(memory_telemetry_store, heuristic_slo_agent):
    store = memory_telemetry_store
    await _service(_ago(days=60))
    old = await _slo(operation="GET /old")
    await write_traffic(store, SERVICE, "GET /old", requests=1_000_000, at=_ago(minutes=2))
    await _established(store, SERVICE, "GET /old")
    new = await _slo(operation="POST /brand-new")
    # 5 failed requests: the least a window measures on (windows.MIN_REQUESTS); fewer is "No data"
    await write_traffic(store, SERVICE, "POST /brand-new", requests=5, errors=5, at=_ago(minutes=2))

    budget = (await _measure(new)).budget
    assert budget.warming_up is True
    assert budget.status == "warming_up"
    assert budget.firing_alert is None
    assert [row.covered for row in budget.burn_windows] == [False] * 4
    assert budget.warming_up_until is not None and budget.warming_up_until > _now() + timedelta(hours=23)

    assert _alerts(await heuristic_slo_agent.run_cycle()) == []
    assert await _freezes(_error_budget_agent()) == []
    assert (await _measure(old)).budget.warming_up is False


async def test_an_slo_without_a_service_row_starts_from_its_own_traffic(memory_telemetry_store):
    slo = await _slo(service="never-discovered")
    # At the floor (windows.MIN_REQUESTS): fewer is "No data", which has no warm-up or burn table to read
    await write_traffic(memory_telemetry_store, "never-discovered", OPERATION, requests=5, errors=5, at=_ago(minutes=2))

    budget = (await _measure(slo)).budget
    assert budget.warming_up is True
    assert budget.firing_alert is None
    assert [row.covered for row in budget.burn_windows] == [False] * 4


async def test_a_key_with_history_is_covered_however_new_its_last_failure(memory_telemetry_store):
    store = memory_telemetry_store
    await _service(_ago(days=60))
    slo = await _slo()
    await _established(store)
    await write_traffic(store, SERVICE, OPERATION, requests=2000, errors=2000, at=_ago(minutes=1))

    budget = (await _measure(slo)).budget
    assert budget.warming_up is False
    assert [row.covered for row in budget.burn_windows] == [True] * 4
    assert budget.firing_alert is not None


async def test_retention_under_a_day_is_not_a_warm_up_for_a_key(memory_telemetry_store):
    from agenttel_server.models.telemetry_store import RetentionSettings

    store = memory_telemetry_store
    await _service(_ago(days=60))
    slo = await _slo()
    await write_traffic(store, SERVICE, OPERATION, requests=100, at=_ago(hours=6))
    await store.apply_retention(RetentionSettings(raw_days=1, log_days=1))

    assert (await _measure(slo)).budget.warming_up is False


# --- too few requests ---------------------------------------------------------------------


@pytest.mark.parametrize("label,first_seen,earlier", [
    ("an hour old, 20 good", timedelta(minutes=61), [(20, timedelta(minutes=59))]),
    ("three hours old, 10 good", timedelta(hours=3), [(5, timedelta(hours=3, minutes=-1)), (5, timedelta(hours=2))]),
    ("a good month, a long gap", timedelta(days=40), [(100_000, timedelta(days=20))]),
])
async def test_one_failed_request_fires_no_row(memory_telemetry_store, heuristic_slo_agent, label, first_seen, earlier):
    store = memory_telemetry_store
    await _service(_now() - first_seen)
    slo = await _slo()
    for requests, age in earlier:
        await write_traffic(store, SERVICE, OPERATION, requests=requests, at=_now() - age)
    await write_traffic(store, SERVICE, OPERATION, requests=1, errors=1, at=_ago(minutes=2))

    budget = (await _measure(slo)).budget
    assert budget.firing_alert is None, label
    assert not any(row.firing for row in budget.burn_windows), label
    assert _alerts(await heuristic_slo_agent.run_cycle()) == [], label


async def test_a_row_says_when_its_rates_pass_on_too_few_requests(memory_telemetry_store):
    store = memory_telemetry_store
    await _service(_ago(days=60))
    slo = await _slo()
    await _established(store)
    await write_traffic(store, SERVICE, OPERATION, requests=1, errors=1, at=_ago(minutes=2))

    fast = (await _measure(slo)).budget.burn_windows[0]
    assert fast.short_burn_rate >= fast.threshold
    assert fast.enough_traffic is False
    assert fast.firing is False


async def test_enough_failures_fire_on_a_quiet_service(memory_telemetry_store):
    store = memory_telemetry_store
    await _service(_ago(days=60))
    slo = await _slo()
    await write_traffic(store, SERVICE, OPERATION, requests=20, at=_ago(days=2))
    await write_traffic(store, SERVICE, OPERATION, requests=6, errors=6, at=_ago(minutes=2))

    budget = (await _measure(slo)).budget
    assert budget.firing_alert is not None
    assert budget.burn_windows[0].enough_traffic is True


async def test_one_slow_request_fires_no_latency_row(memory_telemetry_store):
    store = memory_telemetry_store
    await _service(_ago(days=60))
    slo = await _slo(SloType.LATENCY, 100.0)
    await write_traffic(store, SERVICE, OPERATION, requests=1000, latency_ms=20.0, at=_ago(days=5))
    await write_traffic(store, SERVICE, OPERATION, requests=1, latency_ms=5000.0, at=_ago(minutes=2))

    assert (await _measure(slo)).alerts == []


async def test_a_burst_on_many_slos_of_a_service_is_one_alert(memory_telemetry_store, heuristic_slo_agent, monkeypatch):
    from agenttel_server.core.notifications import notification_service

    store = memory_telemetry_store
    await _service(_ago(days=60))
    slos = [await _slo(operation=f"op{i}", name=f"op{i}") for i in range(30)]
    for slo in slos:
        await _established(store, SERVICE, slo.operation_name)
        await write_traffic(store, SERVICE, slo.operation_name, requests=2000, errors=2000, at=_ago(minutes=1))
    sent = []

    async def send(**kwargs):
        sent.append(kwargs)

    monkeypatch.setattr(notification_service, "send", send)

    alerts = _alerts(await heuristic_slo_agent.run_cycle())
    assert len(alerts) == 1
    assert {entry["slo_id"] for entry in alerts[0].params["slos"]} == {s.id for s in slos}
    assert alerts[0].description.endswith(" and 20 more.")  # the worst by name, nine more, then the other 20 counted
    assert len([n for n in sent if n.get("event_type") == "slo_alert"]) == 1
    active = heuristic_slo_agent.memory.get("active_alerts", [])
    assert {a["slo_id"] for a in active} == {s.id for s in slos}
    assert _alerts(await heuristic_slo_agent.run_cycle()) == []  # each SLO's dedup holds


async def test_one_slo_alerting_keeps_the_single_alert_shape(memory_telemetry_store, heuristic_slo_agent):
    store = memory_telemetry_store
    await _service(_ago(days=60))
    slo = await _slo()
    await _established(store)
    await write_traffic(store, SERVICE, OPERATION, requests=2000, errors=2000, at=_ago(minutes=1))

    alerts = _alerts(await heuristic_slo_agent.run_cycle())
    assert len(alerts) == 1
    assert alerts[0].params["slo_id"] == slo.id
    assert alerts[0].description.startswith(f"{OPERATION} availability (99.9%) is burning at ")  # named as the screens name it


async def test_active_alerts_lose_an_alert_when_its_row_stops_firing(memory_telemetry_store, heuristic_slo_agent):
    store = memory_telemetry_store
    await _service(_ago(days=60))
    await _slo()
    await _established(store)
    await write_traffic(store, SERVICE, OPERATION, requests=2000, errors=2000, at=_ago(minutes=4))
    await heuristic_slo_agent.run_cycle()
    assert len(heuristic_slo_agent.memory.get("active_alerts", [])) == 1

    store._now = lambda: _now() + timedelta(hours=8)  # past the rows that held it
    await write_traffic(store, SERVICE, OPERATION, requests=1000, at=_now() + timedelta(hours=7, minutes=59))
    from agenttel_server.agents.slo import agent as agent_module

    real_datetime = agent_module.datetime

    class Later(real_datetime):
        @classmethod
        def now(cls, tz=None):
            return real_datetime.now(tz) + timedelta(hours=8)

    agent_module.datetime = Later
    try:
        await heuristic_slo_agent.run_cycle()
    finally:
        agent_module.datetime = real_datetime
    assert heuristic_slo_agent.memory.get("active_alerts", []) == []


# --- a real outage early ------------------------------------------------------------------


async def test_a_full_outage_in_a_new_services_first_hour_fires(memory_telemetry_store, heuristic_slo_agent, client):
    store = memory_telemetry_store
    await _service(_ago(minutes=50))
    slo = await _slo()
    healthy = await _slo(operation="GET /fine", name="fine")
    await _established(store, SERVICE, "GET /fine")
    for minute in range(1, 50, 2):
        await write_traffic(store, SERVICE, OPERATION, requests=1000, errors=1000, at=_ago(minutes=minute))

    budget = (await _measure(slo)).budget
    assert budget.warming_up is True
    assert budget.status == "at_risk"
    fast = budget.burn_windows[0]
    assert fast.firing is True
    assert fast.covered is False
    assert budget.firing_alert["severity"] == fast.severity

    assert len(_alerts(await heuristic_slo_agent.run_cycle())) == 1
    rows = (await client.get("/api/slos")).json()["data"]
    assert [row["id"] for row in rows].index(slo.id) < [row["id"] for row in rows].index(healthy.id)


@pytest.mark.parametrize("minutes,fires", [(5, False), (14, False), (20, True), (59, True), (61, True)])
async def test_a_store_switch_holds_an_outage_only_for_15_minutes(memory_telemetry_store, minutes, fires):
    store = memory_telemetry_store
    await _service(_ago(days=60))
    slo = await _slo()
    await _established(store)
    store._started_at = _ago(minutes=minutes)
    await write_traffic(store, SERVICE, OPERATION, requests=2000, errors=2000, at=_ago(minutes=1))

    assert ((await _measure(slo)).budget.firing_alert is not None) is fires


@pytest.mark.parametrize("label,requests,errors,minute", [
    ("low volume", 40, 40, 20),  # too few requests to act on a part of the window
    ("a mild burn", 100_000, 3_000, 16),  # 30x over 16 minutes hasn't spent the row's share yet
])
async def test_the_fast_row_needs_volume_and_real_spend_to_fire_early(memory_telemetry_store, label, requests, errors, minute):
    store = memory_telemetry_store
    await _service(_ago(minutes=minute + 1))
    slo = await _slo()
    await write_traffic(store, SERVICE, OPERATION, requests=requests, errors=errors, at=_ago(minutes=minute))
    await write_traffic(store, SERVICE, OPERATION, requests=requests, errors=errors, at=_ago(minutes=1))

    assert (await _measure(slo)).budget.firing_alert is None, label


# --- p99 ----------------------------------------------------------------------------------


async def test_one_old_slow_request_is_too_few_to_act_on(memory_telemetry_store, heuristic_slo_agent, client):
    store = memory_telemetry_store
    await _service(_ago(days=60))
    slo = await _slo(SloType.LATENCY, 100.0)
    # Beside 4 fast ones: the window holds 5 requests, the least it measures on (windows.MIN_REQUESTS)
    await write_traffic(store, SERVICE, OPERATION, requests=1, latency_ms=500.0, at=_ago(days=29))
    await write_traffic(store, SERVICE, OPERATION, requests=4, latency_ms=20.0, at=_ago(days=29))

    budget = (await _measure(slo)).budget
    assert budget.has_data is True  # no 72-hour rule: it's in the window
    assert (budget.status, budget.status_reason) == ("at_risk", "low_traffic")
    assert budget.budget_remaining == 0.0
    assert (budget.bad, budget.total, budget.allowed_bad) == (1.0, 5.0, 0.05)
    assert budget.low_traffic is True and budget.drives_zones is False

    await heuristic_slo_agent.run_cycle()
    assert (await client.get(f"/api/services/{SERVICE}")).json()["data"]["status"] == "at_risk"
    assert await _freezes(_error_budget_agent()) == []


async def test_a_quiet_latency_slo_keeps_what_its_window_holds(memory_telemetry_store):
    store = memory_telemetry_store
    await _service(_ago(days=60))
    slo = await _slo(SloType.LATENCY, 100.0)
    await write_traffic(store, SERVICE, OPERATION, requests=10_000, latency_ms=500.0, at=_ago(hours=23))
    await write_traffic(store, SERVICE, OPERATION, requests=100, latency_ms=20.0, at=_ago(hours=20))

    first_day = (await _measure(slo)).budget
    assert first_day.status == "warming_up"
    assert first_day.budget_remaining == 0.0

    await write_traffic(store, SERVICE, OPERATION, requests=100, latency_ms=20.0, at=_ago(days=5))
    budget = (await _measure(slo)).budget
    assert budget.status == "breached"
    assert budget.budget_remaining == 0.0
    assert budget.p99_ms is None and budget.burn_rate is None  # no requests in the last hour


async def test_a_latency_slo_shows_the_last_hours_p99_to_read(memory_telemetry_store):
    store = memory_telemetry_store
    await _service(_ago(days=60))
    slo = await _slo(SloType.LATENCY, 100.0)
    await write_traffic(store, SERVICE, OPERATION, requests=100, latency_ms=20.0, at=_ago(minutes=2))

    assert (await _measure(slo)).budget.p99_ms == pytest.approx(20.0, abs=1.0)


async def test_a_budget_spent_in_the_window_still_sets_a_zone_in_a_quiet_hour(memory_telemetry_store):
    store = memory_telemetry_store
    await _service(_ago(days=60))
    slo = await _slo(SloType.LATENCY, 100.0)
    await write_traffic(store, SERVICE, OPERATION, requests=1000, latency_ms=500.0, at=_ago(days=2))

    budget = (await _measure(slo)).budget
    assert budget.status == "breached"
    assert budget.burn_rate is None
    assert budget.drives_zones is True  # the same as an availability budget: it isn't old news


async def test_a_slow_last_hour_still_breaches_and_freezes(memory_telemetry_store, heuristic_slo_agent):
    store = memory_telemetry_store
    await _service(_ago(days=60))
    await _slo(SloType.LATENCY, 100.0)
    await write_traffic(store, SERVICE, OPERATION, requests=1000, latency_ms=20.0, at=_ago(days=3))
    await write_traffic(store, SERVICE, OPERATION, requests=1000, latency_ms=500.0, at=_ago(minutes=2))

    await heuristic_slo_agent.run_cycle()
    assert await _freezes(_error_budget_agent()) != []


async def test_a_latency_slo_reads_the_same_alone_and_in_a_batch(memory_telemetry_store):
    store = memory_telemetry_store
    await _service(_ago(days=200))
    latency = await _slo(SloType.LATENCY, 100.0, window_days=90)
    other = await _slo(service="other", window_days=30)
    await write_traffic(store, "other", OPERATION, requests=10, at=_ago(minutes=2))
    await write_traffic(store, SERVICE, OPERATION, requests=100, latency_ms=800.0, at=_ago(days=60))
    await write_traffic(store, SERVICE, OPERATION, requests=1000, latency_ms=20.0, at=_ago(days=20))

    now = _now()
    together = (await measure_slos(get_tenant_id(), [latency, other], now))[latency.id].budget
    alone = (await measure_slos(get_tenant_id(), [latency], now))[latency.id].budget
    assert (together.has_data, together.status, together.bad, together.total) == (
        alone.has_data, alone.status, alone.bad, alone.total,
    )
    assert (alone.bad, alone.total) == (100.0, 1100.0)  # its own 90 days, not the batch's 30


async def test_a_budget_spent_by_a_few_failures_freezes_nothing(memory_telemetry_store, heuristic_slo_agent):
    store = memory_telemetry_store
    await _service(_ago(days=60))
    slo = await _slo()
    # 1 failed of 5: the window holds the least it measures on (windows.MIN_REQUESTS)
    await write_traffic(store, SERVICE, OPERATION, requests=5, errors=1, at=_ago(hours=30))

    budget = (await _measure(slo)).budget
    assert (budget.status, budget.status_reason) == ("at_risk", "low_traffic")  # too few to call it breached
    assert budget.budget_remaining == 0.0  # the sum is the sum
    assert budget.low_traffic is True
    assert budget.drives_zones is False
    await heuristic_slo_agent.run_cycle()
    assert await _freezes(_error_budget_agent()) == []


# --- one SLO can't be read ----------------------------------------------------------------


async def test_a_batch_marked_unavailable_is_retried_slo_by_slo(memory_telemetry_store, monkeypatch):
    store = memory_telemetry_store
    await _service(_ago(days=60))
    good = await _slo(name="good")
    bad = await _slo(service="bad-svc", name="bad")
    await write_traffic(store, SERVICE, OPERATION, requests=100, at=_ago(minutes=2))
    real = store.sli_window

    async def one_row_breaks_the_query(tenant, keys, *args, **kwargs):
        if any(key.service_name == "bad-svc" for key in keys):
            raise TelemetryStoreUnavailableError("a server error about this query")
        return await real(tenant, keys, *args, **kwargs)

    monkeypatch.setattr(store, "sli_window", one_row_breaks_the_query)
    statuses = await measure_slos(get_tenant_id(), [good, bad])
    assert good.id in statuses
    assert bad.id not in statuses


async def test_a_store_that_is_down_still_stops_the_run(memory_telemetry_store):
    await _service(_ago(days=60))
    good = await _slo()
    other = await _slo(service="other")
    memory_telemetry_store.available = False
    with pytest.raises(TelemetryStoreUnavailableError):
        await measure_slos(get_tenant_id(), [good, other])


async def test_an_slo_that_cant_be_read_reads_stale_not_healthy(memory_telemetry_store, heuristic_slo_agent, client, monkeypatch):
    store = memory_telemetry_store
    await _service(_ago(days=60))
    skipped = await _slo(name="skipped")
    fine = await _slo(service="fine", name="fine")
    await _established(store)
    await _established(store, "fine")
    await heuristic_slo_agent.run_cycle()
    before = (await client.get(f"/api/slos/{skipped.id}/budget")).json()["data"]["budget"]
    assert before["status"] == "healthy"
    assert before["stale_since"] is None
    real = store.sli_window

    async def too_costly(tenant, keys, *args, **kwargs):
        if any(key.service_name == SERVICE for key in keys):
            raise TelemetryQueryLimitError("too costly")
        return await real(tenant, keys, *args, **kwargs)

    monkeypatch.setattr(store, "sli_window", too_costly)
    await heuristic_slo_agent.run_cycle()
    after = (await client.get(f"/api/slos/{skipped.id}/budget")).json()["data"]["budget"]
    assert after["status"] == "stale"
    assert after["status_reason"] == "not_measured"
    assert after["stale_since"] is not None
    assert after["computed_at"] == before["computed_at"]
    assert after["budget_remaining"] == before["budget_remaining"]
    assert (await client.get(f"/api/slos/{fine.id}/budget")).json()["data"]["budget"]["status"] == "healthy"

    listed = await client.get("/api/slos")
    assert listed.json()["data"][0]["id"] == skipped.id
    assert listed.json()["data"][0]["budget_stale_since"] is not None
    assert listed.json()["summary"]["stale"] == 1

    monkeypatch.setattr(store, "sli_window", real)
    await heuristic_slo_agent.run_cycle()
    recovered = (await client.get(f"/api/slos/{skipped.id}/budget")).json()["data"]["budget"]
    assert recovered["status"] == "healthy"
    assert recovered["stale_since"] is None


async def test_a_known_breach_stays_breached_while_stale(memory_telemetry_store, heuristic_slo_agent, client, monkeypatch):
    store = memory_telemetry_store
    await _service(_ago(days=60))
    slo = await _slo()
    await write_traffic(store, SERVICE, OPERATION, requests=1000, errors=1000, at=_ago(days=2))
    await heuristic_slo_agent.run_cycle()
    assert (await client.get(f"/api/slos/{slo.id}/budget")).json()["data"]["budget"]["status"] == "breached"

    async def too_costly(*args, **kwargs):
        raise TelemetryQueryLimitError("too costly")

    other = await _slo(service="other")
    await _established(store, "other")
    real = store.sli_window

    async def only_this_one(tenant, keys, *args, **kwargs):
        if any(key.service_name == SERVICE for key in keys):
            await too_costly()
        return await real(tenant, keys, *args, **kwargs)

    monkeypatch.setattr(store, "sli_window", only_this_one)
    await heuristic_slo_agent.run_cycle()
    budget = (await client.get(f"/api/slos/{slo.id}/budget")).json()["data"]["budget"]
    assert budget["status"] == "breached"
    assert budget["stale_since"] is not None
    assert other.id


async def test_a_brief_store_outage_marks_nothing_but_a_long_one_does(memory_telemetry_store, heuristic_slo_agent, client):
    store = memory_telemetry_store
    await _service(_ago(days=60))
    slo = await _slo()
    await _established(store)
    await heuristic_slo_agent.run_cycle()

    store.available = False
    await heuristic_slo_agent.run_cycle()
    assert (await client.get(f"/api/slos/{slo.id}/budget")).json()["data"]["budget"]["status"] == "healthy"

    saved = await storage.get_slo_budget(slo.id)
    await storage.db.execute(
        "UPDATE slo_budgets SET computed_at = ? WHERE slo_id = ?",
        ((saved.computed_at - timedelta(minutes=10)).isoformat(), slo.id),
    )
    await storage.db.commit()
    await heuristic_slo_agent.run_cycle()
    assert (await client.get(f"/api/slos/{slo.id}/budget")).json()["data"]["budget"]["status"] == "stale"


async def test_a_patch_during_an_outage_says_the_budget_is_stale(memory_telemetry_store, heuristic_slo_agent, client):
    store = memory_telemetry_store
    await _service(_ago(days=60))
    slo = await _slo()
    await _established(store)
    await heuristic_slo_agent.run_cycle()

    store.available = False
    response = await client.patch(f"/api/slos/{slo.id}", json={"target": 0.99, "reason": "while it is down"})
    assert response.status_code == 200
    budget = (await client.get(f"/api/slos/{slo.id}/budget")).json()["data"]["budget"]
    assert budget["status"] == "stale"
    assert budget["stale_since"] is not None


async def test_the_history_route_says_a_query_limit_is_a_query_limit(memory_telemetry_store, client, monkeypatch):
    store = memory_telemetry_store
    await _service(_ago(days=60))
    slo = await _slo()

    async def too_costly(*args, **kwargs):
        raise TelemetryQueryLimitError("too costly")

    monkeypatch.setattr(store, "sli_series", too_costly)
    for path in ("budget-history", "series?window=1h", "status-history?period=30d"):
        response = await client.get(f"/api/slos/{slo.id}/{path}")
        assert response.status_code == 422, path
        assert "unavailable" not in response.text.lower(), path

    store.available = False
    monkeypatch.undo()
    for path in ("budget-history", "series?window=1h", "status-history?period=30d"):
        response = await client.get(f"/api/slos/{slo.id}/{path}")
        assert (response.status_code, response.json()["detail"]) == (503, "The telemetry store isn't answering."), path


async def test_a_series_batch_over_the_limit_is_split(memory_telemetry_store, monkeypatch):
    from agenttel_server.platform.slo.reads import slo_series

    store = memory_telemetry_store
    slos = [await _slo(service=f"s{i}") for i in range(4)]
    for slo in slos:
        await write_traffic(store, slo.service_name, OPERATION, requests=10, at=_ago(minutes=30))
    real = store.sli_series

    async def two_keys_at_most(tenant, keys, *args, **kwargs):
        if len(keys) > 2:
            raise TelemetryQueryLimitError("too many rows")
        return await real(tenant, keys, *args, **kwargs)

    monkeypatch.setattr(store, "sli_series", two_keys_at_most)
    now = _now()
    series = await slo_series(get_tenant_id(), slos, now - timedelta(hours=2), now, HOUR, now=now)
    assert set(series) == {s.id for s in slos}
    assert all(sum(b.total for b in s.buckets) == 10 for s in series.values())


@pytest.mark.parametrize("body", [
    {"service_name": "x" * 150_000},
    {"service_name": "checkout", "operation_name": "x" * 150_000},
    {"name": "x" * 150_000, "service_name": "checkout"},
])
async def test_a_very_long_name_is_refused(memory_telemetry_store, client, body):
    response = await client.post("/api/slos", json={
        "name": "n", "slo_type": "availability", "target": 0.999, **body,
    })
    assert response.status_code == 422


@pytest.mark.parametrize("operation,saved", [("  ", None), ("", None), ("  GET /x ", "GET /x"), (None, None)])
async def test_an_operation_name_is_stripped_and_blank_means_none(memory_telemetry_store, client, operation, saved):
    response = await client.post("/api/slos", json={
        "name": "n", "service_name": "checkout", "operation_name": operation,
        "slo_type": "availability", "target": 0.999,
    })
    assert response.status_code == 200
    assert response.json()["data"]["operation_name"] == saved


# --- corrections --------------------------------------------------------------------------


async def test_a_double_clicked_correction_is_saved_once(memory_telemetry_store, client):
    store = memory_telemetry_store
    await _service(_ago(days=60))
    slo = await _slo()
    hour = floor_to(_ago(hours=5), HOUR)
    await write_traffic(store, SERVICE, OPERATION, requests=10_000, at=_ago(days=1))
    await write_traffic(store, SERVICE, OPERATION, requests=100, errors=5, at=hour + timedelta(minutes=5))
    await write_traffic(store, SERVICE, OPERATION, requests=100, errors=5, at=hour + timedelta(hours=1))
    body = {"start": hour.isoformat(), "end": (hour + timedelta(minutes=10)).isoformat(), "reason": "double click"}

    responses = await asyncio.gather(*[
        client.post(f"/api/slos/{slo.id}/correction-windows", json=body) for _ in range(4)
    ])
    assert sorted(r.status_code for r in responses) == [201, 422, 422, 422]
    assert len(await storage.list_correction_windows(slo.id)) == 1
    budget = (await _measure(slo)).budget
    assert budget.budget_remaining == round(1 - (5 / 10_100) / 0.001, 4)


async def test_overlapping_corrections_already_saved_subtract_once(memory_telemetry_store):
    from agenttel_server.models.slo import CorrectionWindow

    store = memory_telemetry_store
    await _service(_ago(days=60))
    slo = await _slo()
    hour = floor_to(_ago(hours=5), HOUR)
    await write_traffic(store, SERVICE, OPERATION, requests=10_000, at=_ago(days=1))
    await write_traffic(store, SERVICE, OPERATION, requests=100, errors=5, at=hour + timedelta(minutes=5))
    await write_traffic(store, SERVICE, OPERATION, requests=100, errors=5, at=hour + timedelta(hours=1))
    for start, end in ((0, 10), (0, 10), (5, 15)):  # rows from before saving checked
        await storage.create_correction_window(CorrectionWindow(
            id=str(uuid.uuid4()), slo_id=slo.id, start=hour + timedelta(minutes=start),
            end=hour + timedelta(minutes=end), reason="old rows", created_by="x",
        ))

    budget = (await _measure(slo)).budget
    assert budget.budget_remaining == round(1 - (5 / 10_100) / 0.001, 4)


async def test_a_correction_on_a_latency_slo_takes_out_its_slow_requests(memory_telemetry_store, client):
    await _service(_ago(days=60))
    slo = await _slo(SloType.LATENCY, 100.0)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, latency_ms=50.0, at=_ago(hours=3))
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=100, latency_ms=500.0, at=_ago(minutes=25))
    assert (await _measure(slo)).budget.bad == 100.0

    response = await client.post(f"/api/slos/{slo.id}/correction-windows", json={
        "start": _ago(minutes=40).isoformat(), "end": _ago(minutes=10).isoformat(), "reason": "bad deploy",
    })

    assert response.status_code == 201, response.text
    saved = await storage.get_slo_budget(slo.id)
    assert (saved.bad, saved.total, saved.budget_remaining) == (0.0, 1000.0, 1.0)


async def test_budget_series_and_burn_history_remove_corrections(memory_telemetry_store, client):
    store = memory_telemetry_store
    await _service(_ago(days=60))
    slo = await _slo()
    await write_traffic(store, SERVICE, OPERATION, requests=1_000_000, at=_ago(days=3))
    hour = floor_to(_ago(hours=3), HOUR)
    for minute in range(0, 60, 5):
        await write_traffic(store, SERVICE, OPERATION, requests=1000, errors=1000, at=hour + timedelta(minutes=minute, seconds=10))
    await write_traffic(store, SERVICE, OPERATION, requests=100, at=_ago(minutes=2))
    response = await client.post(f"/api/slos/{slo.id}/correction-windows", json={
        "start": hour.isoformat(), "end": (hour + HOUR).isoformat(), "reason": "excluded",
    })
    assert response.status_code == 201

    now = _now()
    points = (await budget_series(get_tenant_id(), [slo], now, 24))[slo.id]
    assert points
    assert min(p["budget_remaining"] for p in points) == 1.0
    assert max(p["burn_rate"] for p in points) == 0.0  # the corrected hour is a gap, not a burn
    assert all(p["timestamp"] != hour.isoformat() for p in points)

    history = await service_burn_history(get_tenant_id(), [slo], now)
    assert max(step["burn_rate"] for step in history[SERVICE]) == 0.0
    assert min(step["budget_remaining"] for step in history[SERVICE] if step["budget_remaining"] is not None) == 1.0


# --- reports and small leftovers ----------------------------------------------------------


async def test_a_breached_slo_in_a_quiet_hour_counts_as_missing(memory_telemetry_store, heuristic_slo_agent):
    store = memory_telemetry_store
    await _service(_ago(days=60))
    await _slo(name="breached-quiet")
    await write_traffic(store, SERVICE, OPERATION, requests=1000, errors=1000, at=_ago(hours=30))
    await _service(_ago(days=60), name="svc2")
    await _slo(service="svc2", name="healthy-busy")
    await _established(store, "svc2")
    await write_traffic(store, "svc2", OPERATION, requests=1000, at=_ago(minutes=2))

    actions = await heuristic_slo_agent.run_cycle()
    report = next(a for a in actions if a.action_type == "generate_slo_report").params["report"]
    assert (report["slos_meeting_target"], report["total_slos"], report["compliance_pct"]) == (1, 2, 50.0)
    by_service = {entry["service"]: entry for entry in report["service_breakdown"]}
    assert by_service[SERVICE]["compliance_pct"] == 0.0
    assert by_service["svc2"]["compliance_pct"] == 100.0


async def test_the_compliance_report_leaves_out_a_warming_budget():
    report = await generate_compliance_report(_FakeMemory(), [
        {"slo_id": "a", "service": "s", "budget_remaining": 0.0, "burn_rate": None, "warming_up": True},
        {"slo_id": "b", "service": "s", "budget_remaining": 0.9, "burn_rate": 0.1},
    ])
    assert (report["slos_meeting_target"], report["total_slos"]) == (1, 1)


class _FakeMemory:
    def get(self, key, default=None):
        return default


async def test_the_compliance_tool_counts_a_quiet_breach_as_missing(memory_telemetry_store):
    from agenttel_server.agents.slo import tools

    await _service(_ago(days=60))
    breached = await _slo(name="breached")
    fine = await _slo(service="svc2", name="fine")
    await storage.save_slo_budget(SloBudget(slo_id=breached.id, budget_remaining=0.0, burn_rate=None))
    await storage.save_slo_budget(SloBudget(slo_id=fine.id, budget_remaining=0.9, burn_rate=0.1))

    output = await tools._tool_get_slo_compliance(tools.SLOComplianceInput(), None)
    assert (output.slos_meeting_target, output.total_slos) == (1, 2)
    assert output.compliance_pct == 50.0


def test_a_target_recommendation_never_rounds_to_one():
    assert _target_for_baseline("availability", 0.0) == 0.9999
    assert _target_for_baseline("availability", 0.000001) == 0.9999
    assert _target_for_baseline("availability", 0.001) == 0.997


async def test_a_seven_day_slo_on_seven_day_retention_is_not_cut_short(request):
    from agenttel_server.platform.slo.charts import budget_history
    from agenttel_server.platform.telemetry_store import telemetry_store

    backend = PostgresTelemetryStore(request.getfixturevalue("_pg_storage"), build_index=False, retention_days=7)
    previous = telemetry_store.backend
    telemetry_store.set_backend(backend)
    try:
        await _service(_ago(days=60))
        slo = await _slo(window_days=7)
        await write_traffic(backend, SERVICE, OPERATION, requests=1000, at=_ago(days=6, hours=23, minutes=30))

        assert (await _measure(slo)).budget.covered_from is None
        history = await budget_history(get_tenant_id(), slo, _now())
        assert history.points[-1].partial is False
        assert history.points[-2].partial is False
        # Older points do miss days of their windows, and say so.
        assert history.points[0].partial is True
    finally:
        telemetry_store.set_backend(previous)


async def test_the_report_row_says_an_alert_fired_while_warming_up(memory_telemetry_store, heuristic_slo_agent, client):
    store = memory_telemetry_store
    await _service(_ago(minutes=50))
    slo = await _slo()
    for minute in range(1, 50, 2):
        await write_traffic(store, SERVICE, OPERATION, requests=1000, errors=1000, at=_ago(minutes=minute))
    await heuristic_slo_agent.run_cycle()

    data = (await client.get("/api/report?from=now-24h&to=now")).json()["data"]
    row = next(r for r in data["slos"] if r["slo_id"] == slo.id)
    assert row["result"] == "warming_up"
    assert row["status_now"] == "at_risk"
    assert row["note"]["code"] == "alert_firing"


async def test_the_report_warms_up_a_new_operation_as_the_slo_page_does(memory_telemetry_store, heuristic_slo_agent, client):
    store = memory_telemetry_store
    await _service(_ago(days=60))
    slo = await _slo(operation="POST /brand-new")
    await write_traffic(store, SERVICE, "POST /brand-new", requests=1, errors=1, at=_ago(minutes=2))
    await heuristic_slo_agent.run_cycle()

    data = (await client.get("/api/report?from=now-24h&to=now")).json()["data"]
    row = next(r for r in data["slos"] if r["slo_id"] == slo.id)
    assert row["result"] == "warming_up"


async def test_the_status_history_route_says_corrections_stay_in(client):
    schema = (await client.get("/openapi.json")).json()
    described = schema["paths"]["/api/slos/{slo_id}/status-history"]["get"]["description"]
    assert "correction" in described.lower()
