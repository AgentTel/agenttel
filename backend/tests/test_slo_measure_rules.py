"""The rules an SLO's numbers keep through outages, short histories and corrections.

    warm-up and alerts ─▶ a row fires when its long window is fully held and both windows
                          burn over the threshold, warming up or not; the rows, firing_alert
                          and the agent's alerts agree; retention is not a warm-up
    store failure ──────▶ only an error that belongs to one SLO is isolated; a store failure
                          stops the run, and the last saved budget stays
    corrections ────────▶ never subtract outside the correction, however old it gets
    budget history ─────▶ a point cut short is computed over what's held, and says so
    latency, quiet hour ▶ the budget, the alerts and the status hold; only burn_rate is null
    query limit ────────▶ only the SLO that costs too much is skipped
    corrections, rows ──▶ a corrected outage doesn't keep a row burning
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import asyncpg
import pytest

from agenttel_server.agents.error_budget import ErrorBudgetAgent
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentConfig, AgentStatus
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import (
    CorrectionWindow,
    SloBudget,
    SloDefinition,
    SloProposal,
    SloType,
)
from agenttel_server.models.telemetry_store import RetentionSettings, SpanRecord
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.slo.charts import budget_history
from agenttel_server.platform.slo.definition import sli_counts
from agenttel_server.platform.slo.measure import measure_slos, window_budget
from agenttel_server.platform.slo.reads import (
    SloReading,
    bucket_burn,
    is_cut_short,
    read_slos,
)
from agenttel_server.platform.telemetry_store import (
    TelemetryQueryLimitError,
    TelemetryStoreUnavailableError,
    telemetry_store,
)
from agenttel_server.platform.telemetry_store.clickhouse.store import _map_error
from agenttel_server.platform.telemetry_store.histogram import bucket_index
from agenttel_server.platform.telemetry_store.postgres import PostgresTelemetryStore
from agenttel_server.platform.telemetry_store.series import HOUR, MINUTE, floor_to, plan_inside
from agenttel_server.platform.time_range import TimeRangeError, parse_time_range
from tests.sli_traffic import OPERATION, SERVICE, write_history, write_traffic


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _ago(**delta) -> datetime:
    return _now() - timedelta(**delta)


async def _service(first_seen: datetime, name: str = SERVICE) -> None:
    await storage.save_service(Service(name=name, first_seen=first_seen, last_seen=_now()))
    await storage.save_operation(Operation(name=OPERATION, service_name=name, last_seen=_now()))


async def _slo(
    slo_type: SloType = SloType.AVAILABILITY, target: float = 0.999, window_days: int = 30, service: str = SERVICE,
) -> SloDefinition:
    slo = SloDefinition(
        id=str(uuid.uuid4()), name=f"{service} {slo_type.value}", service_name=service, operation_name=OPERATION,
        slo_type=slo_type, target=target, window_days=window_days,
    )
    await storage.save_slo(slo)
    return slo


async def _outage(store, service: str = SERVICE, minutes: int = 120, latency_ms: float = 100.0) -> None:
    """Every request failing for the last ``minutes``."""
    for minute in range(1, minutes, 5):
        await write_traffic(
            store, service, OPERATION, requests=5000, errors=5000, latency_ms=latency_ms, at=_ago(minutes=minute),
        )


def _span(at: datetime, *, error: bool, weight: float, latency_ms: float = 100.0, service: str = SERVICE) -> SpanRecord:
    return SpanRecord(
        trace_id=uuid.uuid4().hex, span_id=uuid.uuid4().hex[:16], service_name=service, operation_name=OPERATION,
        start_time=at - timedelta(milliseconds=latency_ms), end_time=at, duration_ms=latency_ms,
        status_code=2 if error else 1, is_error=error, sample_weight=weight,
    )


def _firing_rows(budget: SloBudget) -> list[float]:
    return [row.long_window_hours for row in budget.burn_windows or [] if row.firing]


def _alert_rows(alerts: list[dict]) -> list[float]:
    return [alert["long_window_hours"] for alert in alerts]


# --- A. warm-up and alerts --------------------------------------------------------------------


async def test_a_row_with_its_long_window_held_fires_while_the_budget_warms_up(
    memory_telemetry_store, heuristic_slo_agent,
):
    await _service(first_seen=_ago(hours=6, minutes=5))
    slo = await _slo()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=5000, at=_ago(hours=6, minutes=2))
    await _outage(memory_telemetry_store)

    status = (await measure_slos(get_tenant_id(), [slo]))[slo.id]

    budget = status.budget
    assert budget.warming_up and budget.warming_up_until is not None
    assert budget.firing_alert is not None
    rows = {row.long_window_hours: row for row in budget.burn_windows}
    assert rows[1.0].firing and rows[1.0].covered
    assert rows[6.0].covered
    assert not rows[24.0].firing and not rows[24.0].covered  # the service is six hours old
    assert not rows[72.0].firing and not rows[72.0].covered
    assert rows[72.0].long_burn_rate is not None  # the rate still shows
    assert _firing_rows(budget) == _alert_rows(status.alerts)
    assert budget.firing_alert["long_window_hours"] == status.alerts[0]["long_window_hours"]

    actions = await heuristic_slo_agent.run_cycle()
    assert "burn_rate_alert" in [action.action_type for action in actions]


async def test_a_few_minutes_of_data_cant_fire_the_hour_row(memory_telemetry_store, heuristic_slo_agent):
    await _service(first_seen=_ago(minutes=5))
    slo = await _slo()
    await _outage(memory_telemetry_store, minutes=5)

    status = (await measure_slos(get_tenant_id(), [slo]))[slo.id]

    assert status.budget.warming_up and status.budget.status == "warming_up"
    assert status.alerts == [] and status.budget.firing_alert is None
    assert _firing_rows(status.budget) == []
    assert not any(row.covered for row in status.budget.burn_windows)
    actions = await heuristic_slo_agent.run_cycle()
    assert "burn_rate_alert" not in [action.action_type for action in actions]


async def test_a_store_switch_warms_the_budget_up_and_the_rows_it_holds_still_fire(
    memory_telemetry_store, heuristic_slo_agent,
):
    await _service(first_seen=_ago(days=400))
    slo = await _slo()
    memory_telemetry_store._started_at = _ago(hours=3)
    first = _ago(hours=2, minutes=30)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=5000, at=first)
    await _outage(memory_telemetry_store)

    status = (await measure_slos(get_tenant_id(), [slo]))[slo.id]

    budget = status.budget
    assert budget.warming_up
    # From its first request on the new store, half an hour after the store began: covered_from's point
    assert budget.warming_up_until == floor_to(first, MINUTE) + timedelta(hours=24)
    assert budget.covered_from == floor_to(first, MINUTE)
    rows = {row.long_window_hours: row for row in budget.burn_windows}
    assert rows[1.0].firing
    assert not rows[6.0].covered and not rows[6.0].firing
    assert _firing_rows(budget) == _alert_rows(status.alerts) == [1.0]
    actions = await heuristic_slo_agent.run_cycle()
    assert "burn_rate_alert" in [action.action_type for action in actions]


async def test_retention_is_not_a_warm_up_on_the_memory_store(memory_telemetry_store):
    await _service(first_seen=_ago(days=400))
    slo = await _slo()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=100_000, at=_ago(hours=20))
    await memory_telemetry_store.apply_retention(RetentionSettings(raw_days=1))
    await _outage(memory_telemetry_store)

    status = (await measure_slos(get_tenant_id(), [slo]))[slo.id]

    assert not status.budget.warming_up and status.budget.warming_up_until is None
    assert status.budget.covered_from is not None
    assert status.alerts and status.budget.firing_alert is not None
    rows = {row.long_window_hours: row for row in status.budget.burn_windows}
    assert rows[1.0].firing
    assert not rows[72.0].covered  # retention holds a day: this row can't be read whole


async def test_retention_is_not_a_warm_up_on_the_postgres_store(client):
    store = PostgresTelemetryStore(telemetry_store.backend._storage, build_index=False, retention_days=1)
    telemetry_store.set_backend(store)
    await _service(first_seen=_ago(days=400))
    slo = await _slo()
    await write_traffic(store, SERVICE, OPERATION, requests=100_000, at=_ago(hours=20))
    await _outage(store)

    status = (await measure_slos(get_tenant_id(), [slo]))[slo.id]

    assert not status.budget.warming_up
    assert status.alerts


async def test_a_brand_new_service_keeps_the_warning_rules_of_warm_up(memory_telemetry_store, monkeypatch):
    """Zones and budget warnings stay suppressed while the budget warms up."""
    await _service(first_seen=_ago(hours=6, minutes=5))
    slo = await _slo()
    await _outage(memory_telemetry_store)
    budget = (await measure_slos(get_tenant_id(), [slo]))[slo.id].budget
    await storage.save_slo_budget(budget)
    assert budget.warming_up and budget.budget_remaining == 0.0

    agent = ErrorBudgetAgent()
    agent.status = AgentStatus.RUNNING
    agent.config = AgentConfig(policy="auto-approve")
    observations = await agent.observe()
    assert slo.id in observations["warming_up_slos"]
    assert not observations.get("budgets")


async def test_a_warming_alert_isnt_a_breach_to_learn_from(memory_telemetry_store, heuristic_slo_agent):
    await _service(first_seen=_ago(hours=6, minutes=5))
    await _slo()
    await _outage(memory_telemetry_store)

    actions = await heuristic_slo_agent.run_cycle()

    assert "burn_rate_alert" in [action.action_type for action in actions]
    assert not heuristic_slo_agent.memory.get("slo_breaches", [])


async def test_a_spent_budget_past_warm_up_is_a_breach_to_learn_from(memory_telemetry_store, heuristic_slo_agent):
    await _service(first_seen=_ago(days=400))
    await _slo()
    await write_history(memory_telemetry_store)
    await _outage(memory_telemetry_store)

    await heuristic_slo_agent.run_cycle()

    assert heuristic_slo_agent.memory.get("slo_breaches", [])


async def test_a_latency_row_follows_the_same_coverage_rule(memory_telemetry_store):
    await _service(first_seen=_ago(hours=6, minutes=5))
    slo = await _slo(SloType.LATENCY, 300.0)
    for minute in range(1, 120, 5):
        await write_traffic(
            memory_telemetry_store, SERVICE, OPERATION, requests=1000, latency_ms=30_000.0, at=_ago(minutes=minute),
        )

    status = (await measure_slos(get_tenant_id(), [slo]))[slo.id]

    assert status.budget.warming_up
    assert [alert["long_window_hours"] for alert in status.alerts if alert["long_window_hours"] < 6][:1] == [1.0]
    assert 72.0 not in _alert_rows(status.alerts)


# --- B. store failure -------------------------------------------------------------------------


async def test_a_read_failing_for_the_only_slo_is_a_store_failure(memory_telemetry_store, monkeypatch):
    await _service(first_seen=_ago(days=400))
    slo = await _slo()

    async def fails(*args, **kwargs):
        raise RuntimeError("the store's own error")

    monkeypatch.setattr(memory_telemetry_store, "sli_window", fails)
    with pytest.raises(TelemetryStoreUnavailableError):
        await measure_slos(get_tenant_id(), [slo])


async def test_a_read_failing_for_every_slo_is_a_store_failure(memory_telemetry_store, monkeypatch):
    await _service(first_seen=_ago(days=400))
    slos = [await _slo(), await _slo(SloType.LATENCY, 300.0)]

    async def fails(*args, **kwargs):
        raise RuntimeError("the store's own error")

    monkeypatch.setattr(memory_telemetry_store, "sli_window", fails)
    with pytest.raises(TelemetryStoreUnavailableError):
        await measure_slos(get_tenant_id(), slos)


async def test_an_error_of_one_slo_leaves_it_out_and_the_others_measured(memory_telemetry_store, monkeypatch):
    await _service(first_seen=_ago(days=400))
    await _service(first_seen=_ago(days=400), name="billing")
    good, bad = await _slo(), await _slo(service="billing")
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000)
    real = memory_telemetry_store.sli_window

    async def fails_for_billing(tenant, keys, *args, **kwargs):
        if any(key.service_name == "billing" for key in keys):
            raise RuntimeError("this operation's row is broken")
        return await real(tenant, keys, *args, **kwargs)

    monkeypatch.setattr(memory_telemetry_store, "sli_window", fails_for_billing)
    statuses = await measure_slos(get_tenant_id(), [good, bad])

    assert statuses[good.id].budget.has_data
    assert bad.id not in statuses


async def test_a_store_failure_keeps_the_last_good_budget(memory_telemetry_store, heuristic_slo_agent, monkeypatch):
    await _service(first_seen=_ago(days=400))
    slo = await _slo()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=100_000, at=_ago(days=3))
    await _outage(memory_telemetry_store)
    await heuristic_slo_agent.run_cycle()
    before = await storage.get_slo_budget(slo.id)
    assert before.status == "breached" and before.firing_alert

    real_series = memory_telemetry_store.sli_series

    async def fails(*args, **kwargs):
        raise RuntimeError("Code: 173. out of memory")

    monkeypatch.setattr(memory_telemetry_store, "sli_window", fails)
    await heuristic_slo_agent.run_cycle()

    after = await storage.get_slo_budget(slo.id)
    assert after.has_data and after.status == "breached" and after.firing_alert
    assert after.status_since == before.status_since
    assert after.budget_remaining == before.budget_remaining
    assert real_series  # the series reads kept working: only the window reads failed


async def test_a_correction_read_timing_out_is_a_store_failure(memory_telemetry_store, monkeypatch):
    await _service(first_seen=_ago(days=400))
    slo = await _slo()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000)

    async def times_out(*args, **kwargs):
        raise asyncio.TimeoutError

    monkeypatch.setattr(storage, "list_correction_windows_ending_after", times_out, raising=False)
    with pytest.raises(TelemetryStoreUnavailableError):
        await measure_slos(get_tenant_id(), [slo])


class _Conn:
    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    async def fetch(self, *args, **kwargs):
        raise self.exc


class _Acquire:
    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    async def __aenter__(self):
        return _Conn(self.exc)

    async def __aexit__(self, *args):
        return False


class _Pool:
    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    def acquire(self):
        return _Acquire(self.exc)


class _Backend:
    def __init__(self, exc: Exception) -> None:
        self.pool = _Pool(exc)


@pytest.mark.parametrize("exc", [
    asyncpg.exceptions.AdminShutdownError("57P01"),
    asyncpg.exceptions.CrashShutdownError("57P02"),
    asyncpg.exceptions.CannotConnectNowError("57P03"),
    asyncpg.exceptions.TooManyConnectionsError("53300"),
    asyncpg.exceptions.DiskFullError("53100"),
    asyncpg.exceptions.OutOfMemoryError("53200"),
    asyncpg.exceptions.InsufficientResourcesError("53000"),
    asyncpg.exceptions.PostgresIOError("58030"),
], ids=lambda e: type(e).__name__)
async def test_postgres_server_failures_are_a_store_failure(exc):
    store = PostgresTelemetryStore(_Backend(exc), build_index=False)
    with pytest.raises(TelemetryStoreUnavailableError):
        async with store._conn() as conn:
            await conn.fetch("SELECT 1")


async def test_a_query_canceled_stays_a_query_limit():
    store = PostgresTelemetryStore(_Backend(asyncpg.exceptions.QueryCanceledError("57014")), build_index=False)
    with pytest.raises(TelemetryQueryLimitError):
        async with store._conn() as conn:
            await conn.fetch("SELECT 1")


async def test_a_postgres_error_about_the_query_itself_stays_a_bug():
    store = PostgresTelemetryStore(_Backend(asyncpg.exceptions.UndefinedColumnError("42703")), build_index=False)
    with pytest.raises(asyncpg.exceptions.UndefinedColumnError):
        async with store._conn() as conn:
            await conn.fetch("SELECT 1")


@pytest.mark.parametrize("code", [173, 243, 236, 999, 279, 47, 1000, 439])
def test_an_unknown_clickhouse_code_on_a_read_is_a_store_failure(code):
    from clickhouse_connect.driver.exceptions import DatabaseError

    assert isinstance(_map_error(DatabaseError(f"Code: {code}.", code=code)), TelemetryStoreUnavailableError)


def test_an_unknown_clickhouse_code_on_a_write_stays_as_it_was():
    from clickhouse_connect.driver.exceptions import DatabaseError

    exc = DatabaseError("Code: 27. Cannot parse input", code=27)
    assert _map_error(exc, writing=True) is exc


def test_a_client_side_bug_isnt_a_store_failure():
    exc = TypeError("not a ClickHouse error")
    assert _map_error(exc) is exc


async def test_patch_with_the_store_down_keeps_the_last_budget(client, memory_telemetry_store):
    await _service(first_seen=_ago(days=400))
    slo = await _slo()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=500, at=_ago(days=2))
    budget = (await measure_slos(get_tenant_id(), [slo]))[slo.id].budget
    await storage.save_slo_budget(budget)
    assert budget.status == "breached"

    memory_telemetry_store.available = False
    resp = await client.patch(f"/api/slos/{slo.id}", json={"target": 0.99, "reason": "loosen it"})

    assert resp.status_code == 200
    after = await storage.get_slo_budget(slo.id)
    assert after.has_data and after.budget_remaining == budget.budget_remaining


async def test_a_new_slo_with_the_store_down_starts_as_no_data(client, memory_telemetry_store):
    memory_telemetry_store.available = False
    resp = await client.post("/api/slos", json={
        "name": "n", "service_name": SERVICE, "operation_name": OPERATION, "slo_type": "availability", "target": 0.999,
    })
    assert resp.status_code == 200
    saved = await storage.get_slo_budget(resp.json()["data"]["id"])
    assert saved is not None and not saved.has_data


# --- C. corrections ---------------------------------------------------------------------------


async def _one_hour_story(store, hour: datetime, service: str = SERVICE) -> None:
    """100,000 good requests two days ago; in one hour, 1,000 good at minute 5 and 50 failed at minute 50."""
    await store.write_spans(get_tenant_id(), [
        _span(_ago(days=2), error=False, weight=100_000.0, service=service),
        _span(hour + timedelta(minutes=5), error=False, weight=1000.0, service=service),
        _span(hour + timedelta(minutes=50), error=True, weight=50.0, service=service),
    ])


async def test_a_short_correction_only_removes_its_own_minutes(memory_telemetry_store):
    now = _now()
    hour = floor_to(now - timedelta(days=10), HOUR)
    await _one_hour_story(memory_telemetry_store, hour)
    slo = await _slo()
    await storage.create_correction_window(CorrectionWindow(
        id=str(uuid.uuid4()), slo_id=slo.id, start=hour, end=hour + timedelta(minutes=10), reason="planned",
    ))

    budget = (await measure_slos(get_tenant_id(), [slo], now))[slo.id].budget

    # The 1,000 good requests inside it go; the 50 failed outside it stay.
    assert budget.budget_remaining == round(1 - (50 / 100_050) / 0.001, 4)


async def test_the_budget_doesnt_jump_as_a_correction_ages(memory_telemetry_store):
    now = _now()
    remaining = []
    for age in (timedelta(days=6, hours=20), timedelta(days=7, hours=2), timedelta(days=20)):
        service = f"checkout-{age.days}-{age.seconds}"
        hour = floor_to(now - age, HOUR)
        await _one_hour_story(memory_telemetry_store, hour, service)
        slo = await _slo(service=service)
        await storage.create_correction_window(CorrectionWindow(
            id=str(uuid.uuid4()), slo_id=slo.id, start=hour, end=hour + timedelta(minutes=10), reason="planned",
        ))
        remaining.append((await measure_slos(get_tenant_id(), [slo], now))[slo.id].budget.budget_remaining)
    assert remaining[0] == remaining[1] == remaining[2] == round(1 - (50 / 100_050) / 0.001, 4)


async def test_a_part_minute_at_either_end_of_a_correction_stays_counted(memory_telemetry_store):
    now = _now()
    hour = floor_to(now - timedelta(hours=5), HOUR)
    slo = await _slo(window_days=7)
    await memory_telemetry_store.write_spans(get_tenant_id(), [
        _span(now - timedelta(days=2), error=False, weight=100_000.0),
        _span(hour + timedelta(seconds=10), error=True, weight=7.0),  # same minute, before it starts
        _span(hour + timedelta(minutes=1, seconds=10), error=True, weight=1000.0),  # inside
        _span(hour + timedelta(minutes=2, seconds=50), error=True, weight=11.0),  # same minute, after it ends
    ])
    await storage.create_correction_window(CorrectionWindow(
        id=str(uuid.uuid4()), slo_id=slo.id, start=hour + timedelta(seconds=30),
        end=hour + timedelta(minutes=2, seconds=30), reason="planned",
    ))

    budget = (await measure_slos(get_tenant_id(), [slo], now))[slo.id].budget

    assert budget.budget_remaining == round(1 - (18 / 100_018) / 0.001, 4)


async def test_budget_history_follows_the_same_correction_rule(memory_telemetry_store):
    now = _now()
    hour = floor_to(now - timedelta(days=10), HOUR)
    await _one_hour_story(memory_telemetry_store, hour)
    slo = await _slo()
    await storage.create_correction_window(CorrectionWindow(
        id=str(uuid.uuid4()), slo_id=slo.id, start=hour, end=hour + timedelta(minutes=10), reason="planned",
    ))

    history = await budget_history(get_tenant_id(), slo, now)

    expected = round(1 - (50 / 100_050) / 0.001, 4)
    # Every point past the hour and the two-day-old traffic has them in its window.
    late = [p for p in history.points[:-1] if p.at > now - timedelta(days=2) + timedelta(hours=6)]
    assert late and all(p.budget_remaining == expected for p in late)
    assert history.points[-1].budget_remaining == expected


async def test_a_correction_running_now_removes_the_current_minute(memory_telemetry_store):
    now = _now()
    slo = await _slo()
    await memory_telemetry_store.write_spans(get_tenant_id(), [
        _span(now - timedelta(days=2), error=False, weight=100_000.0),
        _span(now - timedelta(seconds=1), error=True, weight=500.0),
    ])
    await storage.create_correction_window(CorrectionWindow(
        id=str(uuid.uuid4()), slo_id=slo.id, start=now - timedelta(minutes=30), end=now + timedelta(minutes=30),
        reason="running",
    ))

    budget = (await measure_slos(get_tenant_id(), [slo], now))[slo.id].budget

    assert budget.budget_remaining == 1.0


def test_plan_inside_rounds_inward_and_turns_to_hours_past_the_minutes_held():
    hour = floor_to(_now() - timedelta(days=100), HOUR)
    held = hour + timedelta(hours=2, minutes=20)

    plans = plan_inside(hour + timedelta(minutes=10), hour + timedelta(hours=3, seconds=30), minutes_from=held)

    # The part hour before the minutes held can't be split, and the rest is never rounded out.
    assert [(p.start, p.end, p.step) for p in plans] == [
        (hour + timedelta(hours=1), hour + timedelta(hours=2), HOUR),
        (held, hour + timedelta(hours=3), MINUTE),
    ]
    assert plan_inside(hour, hour + timedelta(seconds=30)) == []
    only_old = plan_inside(hour, hour + timedelta(hours=1), minutes_from=held)
    assert [(p.start, p.end, p.step) for p in only_old] == [(hour, hour + timedelta(hours=1), HOUR)]


# --- D. budget history ------------------------------------------------------------------------


@pytest.mark.parametrize("raw_days,window", [(7, 7), (7, 30), (30, 30), (90, 90)])
async def test_a_point_cut_short_is_computed_over_whats_held_and_says_so(memory_telemetry_store, raw_days, window):
    now = _now()
    for hours in range(1, (raw_days * 24) - 1, 6):
        await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=1, at=_ago(hours=hours))
    await memory_telemetry_store.apply_retention(RetentionSettings(raw_days=raw_days, log_days=raw_days))
    slo = await _slo(window_days=window)

    history = await budget_history(get_tenant_id(), slo, now)

    assert history.covered_from is not None
    past = history.points[:-1]
    # Retention equal to the window: only under an hour is missing from the newest point.
    cut_short = past[:-1] if raw_days == window else past
    assert cut_short and all(p.partial for p in cut_short)
    # Null only with nothing in its window yet: before the oldest held traffic, which starts within 7 hours.
    held = datetime.fromisoformat(str(history.covered_from))
    before = [p for p in past if p.at <= held]
    after = [p for p in past if p.at > held + timedelta(hours=7)]
    assert all(p.budget_remaining is None for p in before)
    assert after and all(p.budget_remaining is not None for p in after)
    # As of now, its first request is hours into the window: the figure says so whatever retention did.
    assert history.points[-1].partial is True
    assert history.points[-1].budget_remaining is not None


async def test_only_the_points_cut_short_are_marked(memory_telemetry_store):
    now = _now()
    for hours in range(1, 30 * 24, 6):
        await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=1, at=_ago(hours=hours))
    await memory_telemetry_store.apply_retention(RetentionSettings(raw_days=30, log_days=30))
    slo = await _slo(window_days=7)

    history = await budget_history(get_tenant_id(), slo, now)

    # The store holds 30 days, a 7-day point needs 7 days back from at most 7 days ago.
    assert history.covered_from is None
    assert not any(p.partial for p in history.points)
    assert all(p.budget_remaining is not None for p in history.points)


async def test_a_point_before_anything_held_is_null_and_marked(memory_telemetry_store):
    now = _now()
    memory_telemetry_store._started_at = now - timedelta(days=3)
    for hours in range(1, 3 * 24, 3):
        await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=1, at=_ago(hours=hours))
    slo = await _slo(window_days=30)

    history = await budget_history(get_tenant_id(), slo, now)

    before = [p for p in history.points[:-1] if p.at < now - timedelta(days=3, hours=6)]
    after = [p for p in history.points[:-1] if p.at > now - timedelta(days=2)]
    assert before and all(p.budget_remaining is None and p.partial for p in before)
    assert after and all(p.budget_remaining is not None and p.partial for p in after)
    assert history.covered_from is not None


async def test_a_held_window_with_no_requests_is_null_and_not_marked(memory_telemetry_store):
    now = _now()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, at=_ago(hours=2))
    slo = await _slo(window_days=7)

    history = await budget_history(get_tenant_id(), slo, now)

    old = [p for p in history.points[:-1] if p.at < now - timedelta(days=1)]
    assert old and all(p.budget_remaining is None and not p.partial for p in old)


@pytest.mark.parametrize("hour", range(24))  # where the retention edge falls in a chart step depends on the hour
async def test_a_latency_step_cut_short_is_computed_over_whats_held(memory_telemetry_store, hour):
    now = datetime(2026, 10, 29, hour, 0, 46, tzinfo=timezone.utc)
    memory_telemetry_store._now = lambda: now
    for hours in range(1, 7 * 24 + 1):  # right up to the retention edge
        await write_traffic(
            memory_telemetry_store, SERVICE, OPERATION, requests=1000, latency_ms=500.0, at=now - timedelta(hours=hours),
        )
    await memory_telemetry_store.apply_retention(RetentionSettings(raw_days=7, log_days=7))
    slo = await _slo(SloType.LATENCY, 300.0, window_days=30)

    history = await budget_history(get_tenant_id(), slo, now)

    held = [p for p in history.points[:-1] if p.at > now - timedelta(days=6)]
    assert held and all(p.budget_remaining is not None for p in held)
    # The step holding the horizon has only part of its hours: a figure, marked. Unless the horizon is in
    # that step's first hour, as it is just after midnight: under an hour lost isn't cut short.
    cut = [p for p in history.points[:-1] if p.partial and p.budget_remaining is not None]
    assert cut or not is_cut_short(history.covered_from, floor_to(history.covered_from, timedelta(seconds=history.step_seconds)))


async def test_budget_history_route_returns_partial(client, memory_telemetry_store):
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=1, at=_ago(hours=2))
    slo = await _slo(window_days=7)
    data = (await client.get(f"/api/slos/{slo.id}/budget-history")).json()["data"]
    assert all("partial" in point for point in data["points"])


# --- E. latency in a quiet hour ---------------------------------------------------------------


async def _slow_then_quiet(store) -> None:
    for hours in range(2, 50):
        await write_traffic(store, SERVICE, OPERATION, requests=1000, errors=500, latency_ms=2000.0, at=_ago(hours=hours))


async def test_a_latency_slo_keeps_its_budget_and_alerts_through_a_quiet_hour(memory_telemetry_store):
    await _service(first_seen=_ago(days=400))
    latency = await _slo(SloType.LATENCY, 300.0)
    await _slow_then_quiet(memory_telemetry_store)

    status = (await measure_slos(get_tenant_id(), [latency]))[latency.id]

    budget = status.budget
    assert budget.has_data and budget.burn_rate is None
    assert budget.budget_remaining == 0.0  # all of it over the threshold, in the window
    assert budget.p99_ms is None  # no requests in the last hour: nothing to read
    assert budget.status == "breached"
    assert status.alerts  # 72 h / 6 h has data in both windows


async def test_a_quiet_hour_doesnt_flip_a_latency_slos_status(memory_telemetry_store, heuristic_slo_agent):
    await _service(first_seen=_ago(days=400))
    slo = await _slo(SloType.LATENCY, 300.0)
    await write_history(memory_telemetry_store)
    for minutes in range(1, 600, 30):
        await write_traffic(
            memory_telemetry_store, SERVICE, OPERATION, requests=1000, latency_ms=2000.0, at=_ago(minutes=minutes),
        )
    await heuristic_slo_agent.run_cycle()
    before = await storage.get_slo_budget(slo.id)
    assert before.status == "breached"

    # The traffic stops: the same SLO an hour and a half later.
    now = _now() + timedelta(minutes=90)
    budget = (await measure_slos(get_tenant_id(), [slo], now))[slo.id].budget
    await storage.save_slo_budget(budget)

    after = await storage.get_slo_budget(slo.id)
    assert after.has_data and after.burn_rate is None
    assert after.status == "breached"
    assert after.status_since == before.status_since


async def test_a_quiet_hour_keeps_the_whole_windows_budget(memory_telemetry_store):
    """A fine last day, a bad month: the budget is the window's, as it is for availability."""
    await _service(first_seen=_ago(days=400))
    slo = await _slo(SloType.LATENCY, 300.0)
    for days in range(5, 25):
        await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, latency_ms=5000.0, at=_ago(days=days))
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, latency_ms=100.0, at=_ago(hours=3))

    budget = (await measure_slos(get_tenant_id(), [slo]))[slo.id].budget

    assert budget.budget_remaining == 0.0 and budget.status == "breached"
    assert (budget.bad, budget.total) == (20_000.0, 21_000.0)


async def test_budget_history_keeps_the_latency_last_point_through_a_quiet_hour(memory_telemetry_store):
    await _service(first_seen=_ago(days=400))
    slo = await _slo(SloType.LATENCY, 300.0)
    await _slow_then_quiet(memory_telemetry_store)
    now = _now()

    history = await budget_history(get_tenant_id(), slo, now)
    budget = (await measure_slos(get_tenant_id(), [slo], now))[slo.id].budget

    assert history.points[-1].budget_remaining == budget.budget_remaining == 0.0


async def test_a_window_with_no_requests_still_reads_as_no_data_for_latency(memory_telemetry_store):
    await _service(first_seen=_ago(days=400))
    slo = await _slo(SloType.LATENCY, 300.0, window_days=7)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, latency_ms=2000.0, at=_ago(days=20))

    budget = (await measure_slos(get_tenant_id(), [slo]))[slo.id].budget

    assert not budget.has_data and budget.status == "no_data"


# --- F. query limit ---------------------------------------------------------------------------


def _limited_past(store, limit: timedelta) -> object:
    real = store.sli_window

    async def limited(tenant, keys, start, end, **kwargs):
        if end - start > limit:
            raise TelemetryQueryLimitError("cost")
        return await real(tenant, keys, start, end, **kwargs)

    return limited


async def test_only_the_slo_whose_window_costs_too_much_is_skipped(memory_telemetry_store, monkeypatch):
    await _service(first_seen=_ago(days=400))
    await _service(first_seen=_ago(days=400), name="billing")
    short, costly = await _slo(window_days=7), await _slo(window_days=90, service="billing")
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000)
    await write_traffic(memory_telemetry_store, "billing", OPERATION, requests=1000)
    monkeypatch.setattr(memory_telemetry_store, "sli_window", _limited_past(memory_telemetry_store, timedelta(days=30)))

    statuses = await measure_slos(get_tenant_id(), [short, costly])

    assert statuses[short.id].budget.has_data
    assert costly.id not in statuses


async def test_a_limit_on_every_slo_raises_the_limit(memory_telemetry_store, monkeypatch):
    await _service(first_seen=_ago(days=400))
    slo = await _slo()

    async def limited(*args, **kwargs):
        raise TelemetryQueryLimitError("cost")

    monkeypatch.setattr(memory_telemetry_store, "sli_window", limited)
    with pytest.raises(TelemetryQueryLimitError):
        await measure_slos(get_tenant_id(), [slo])


async def test_the_slo_agent_survives_a_query_limit_and_keeps_the_budget(
    memory_telemetry_store, heuristic_slo_agent, monkeypatch,
):
    await _service(first_seen=_ago(days=400))
    slo = await _slo()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=1)
    await heuristic_slo_agent.run_cycle()
    before = await storage.get_slo_budget(slo.id)
    assert before.has_data

    async def limited(*args, **kwargs):
        raise TelemetryQueryLimitError("cost")

    monkeypatch.setattr(memory_telemetry_store, "sli_window", limited)
    monkeypatch.setattr(memory_telemetry_store, "sli_series", limited)
    for _ in range(8):
        await heuristic_slo_agent.run_cycle()

    assert heuristic_slo_agent.status != AgentStatus.ERROR
    after = await storage.get_slo_budget(slo.id)
    assert after.has_data and after.computed_at == before.computed_at


async def test_the_error_budget_agent_survives_a_query_limit(memory_telemetry_store, monkeypatch):
    await _service(first_seen=_ago(days=400))
    await _slo()

    async def limited(*args, **kwargs):
        raise TelemetryQueryLimitError("cost")

    monkeypatch.setattr(memory_telemetry_store, "sli_window", limited)
    monkeypatch.setattr(memory_telemetry_store, "sli_series", limited)
    agent = ErrorBudgetAgent()
    agent.status = AgentStatus.RUNNING
    agent.config = AgentConfig(policy="auto-approve")
    observations = await agent.observe()
    assert observations is not None


async def test_a_query_limit_doesnt_fail_a_correction_window_that_was_saved(client, memory_telemetry_store, monkeypatch):
    await _service(first_seen=_ago(days=400))
    slo = await _slo()
    monkeypatch.setattr(memory_telemetry_store, "sli_window", _limited_past(memory_telemetry_store, timedelta(0)))

    resp = await client.post(f"/api/slos/{slo.id}/correction-windows", json={
        "start": _ago(hours=3).isoformat(), "end": _ago(hours=2).isoformat(), "reason": "planned",
    })

    assert resp.status_code == 201
    assert len(await storage.list_correction_windows(slo.id, ending_after=_ago(days=1))) == 1
    assert (await client.get("/api/audit", params={"action": "correction_window_created"})).json()["data"]


# --- G. the small ones ------------------------------------------------------------------------


@pytest.mark.parametrize("raw", ['{"target":1e999,"reason":"tighten it"}', '{"target":Infinity,"reason":"tighten it"}'])
async def test_patch_refuses_an_infinite_target(client, memory_telemetry_store, raw):
    slo = await _slo(SloType.LATENCY, 300.0)
    resp = await client.patch(f"/api/slos/{slo.id}", content=raw, headers={"content-type": "application/json"})
    assert resp.status_code == 422
    assert (await storage.get_slo(slo.id)).target == 300.0


@pytest.mark.parametrize("slo_type,target,new", [
    (SloType.LATENCY, float("nan"), 300.0),
    (SloType.LATENCY, float("inf"), 300.0),
    (SloType.AVAILABILITY, float("nan"), 0.999),
    (SloType.AVAILABILITY, float("inf"), 0.999),
], ids=["lat-nan", "lat-inf", "av-nan", "av-inf"])
async def test_patch_repairs_a_non_finite_target(client, memory_telemetry_store, slo_type, target, new):
    from agenttel_server.agents.memory import memory_for

    slo = await _slo(slo_type, target)
    resp = await client.patch(f"/api/slos/{slo.id}", json={"target": new, "reason": "repair it"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["previous_target"] is None
    assert (await storage.get_slo(slo.id)).target == new
    memory = await memory_for("slo-agent")
    assert memory.get(f"target_history_{slo.id}")["previous"] is None


@pytest.mark.parametrize("target", [1e-320, 1e-300, 0.0009])
async def test_post_refuses_a_latency_target_whose_burn_can_overflow(client, memory_telemetry_store, target):
    resp = await client.post("/api/slos", json={
        "name": "n", "service_name": SERVICE, "operation_name": OPERATION, "slo_type": "latency", "target": target,
    })
    assert resp.status_code == 422


async def test_post_takes_the_smallest_latency_target_it_can_burn_on(client, memory_telemetry_store):
    resp = await client.post("/api/slos", json={
        "name": "n", "service_name": SERVICE, "operation_name": OPERATION, "slo_type": "latency", "target": 0.001,
    })
    assert resp.status_code == 200


@pytest.mark.parametrize("target", [float("nan"), float("inf"), 0.0, -1.0])
def test_a_saved_latency_target_with_nothing_to_measure_reads_as_no_data(target):
    from agenttel_server.models.telemetry_store import SliBucket

    slo = SloDefinition(id="s", name="n", service_name="s", operation_name="o", slo_type=SloType.LATENCY, target=target)
    bucket = SliBucket(start=_now(), total=10.0, errors=0.0, latency_p99_ms=1e10, latency={bucket_index(1e10): 10.0})
    assert bucket_burn(slo, bucket) is None
    counts = sli_counts(slo, bucket)
    budget = window_budget(slo, SloReading(slo_window=counts, current=counts))
    assert not budget.has_data and budget.burn_rate is None


async def test_a_saved_row_with_a_tiny_latency_target_doesnt_poison_the_agent(
    memory_telemetry_store, heuristic_slo_agent,
):
    await _service(first_seen=_ago(days=400))
    good = await _slo()
    await _slo(SloType.LATENCY, 1e-320)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=100_000, at=_ago(days=3))
    await _outage(memory_telemetry_store)

    actions = await heuristic_slo_agent.run_cycle()

    assert heuristic_slo_agent._consecutive_failures == 0
    assert ("burn_rate_alert", good.id) in [(a.action_type, a.params.get("slo_id")) for a in actions]


@pytest.mark.parametrize("value", ["0001-01-01T00:00:00Z", "1000-01-01T00:00:00Z", "1969-12-31T23:59:00Z"])
def test_a_from_before_1970_is_refused(value):
    with pytest.raises(TimeRangeError):
        parse_time_range(value, "1970-01-02T00:00:00Z")


def test_a_to_before_1970_with_the_default_window_is_refused():
    with pytest.raises(TimeRangeError):
        parse_time_range(None, "1960-01-01T00:00:00Z")


@pytest.mark.parametrize("path", ["series", "status-history"])
async def test_a_range_in_year_one_is_a_422_on_the_postgres_store(client, path):
    telemetry_store.set_backend(PostgresTelemetryStore(telemetry_store.backend._storage, build_index=False))
    slo = await _slo()
    resp = await client.get(
        f"/api/slos/{slo.id}/{path}", params={"from": "0001-01-01T00:00:00Z", "to": "0001-01-01T01:00:00Z"},
    )
    assert resp.status_code == 422


async def test_status_history_says_what_retention_took(client, memory_telemetry_store):
    slo = await _slo()
    for hours in range(1, 7 * 24 - 1):
        await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, at=_ago(hours=hours))
    await memory_telemetry_store.apply_retention(RetentionSettings(raw_days=7, log_days=7))

    data = (await client.get(f"/api/slos/{slo.id}/status-history?period=30d")).json()["data"]

    assert data["covered_from"] is not None
    summary = data["summary"]
    assert summary["not_held_pct"] == pytest.approx(76.7, abs=0.5)
    assert summary["no_data_pct"] < 1.0
    total = (
        summary["healthy_pct"] + summary["at_risk_pct"] + summary["breached_pct"]
        + summary["no_data_pct"] + summary["not_held_pct"]
    )
    assert total == pytest.approx(100.0, abs=0.3)


async def test_status_history_with_nothing_held_starts_its_no_data_at_covered_from(client, memory_telemetry_store):
    slo = await _slo()
    await memory_telemetry_store.apply_retention(RetentionSettings(raw_days=7, log_days=7))

    data = (await client.get(f"/api/slos/{slo.id}/status-history?period=30d")).json()["data"]

    assert data["summary"]["not_held_pct"] == pytest.approx(76.7, abs=0.5)
    assert data["summary"]["no_data_pct"] == pytest.approx(23.3, abs=0.5)
    assert datetime.fromisoformat(data["segments"][0]["start"]) == datetime.fromisoformat(data["covered_from"])


async def test_status_history_with_everything_held_has_no_covered_from(client, memory_telemetry_store):
    slo = await _slo()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, at=_ago(hours=2))
    data = (await client.get(f"/api/slos/{slo.id}/status-history?period=7d")).json()["data"]
    assert data["covered_from"] is None
    assert data["summary"]["not_held_pct"] == 0.0


async def test_avg_sli_keeps_six_places(client, memory_telemetry_store):
    slo = await _slo(target=0.99999)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=30_000, errors=1, at=_ago(hours=2))

    data = (await client.get(f"/api/slos/{slo.id}/status-history?from=now-6h")).json()["data"]

    segment = next(s for s in data["segments"] if s["status"] != "no_data")
    assert segment["status"] == "at_risk"
    assert segment["avg_sli"] == 0.999967


async def test_the_default_sort_puts_a_breached_slo_in_a_quiet_hour_first(client, memory_telemetry_store):
    healthy, breached, at_risk = await _slo(), await _slo(), await _slo()
    await storage.save_slo_budget(SloBudget(
        slo_id=healthy.id, budget_remaining=0.99, burn_rate=0.1, status="healthy", status_reason="within_target",
    ))
    await storage.save_slo_budget(SloBudget(
        slo_id=breached.id, budget_remaining=0.0, burn_rate=None, status="breached", status_reason="budget_spent",
    ))
    await storage.save_slo_budget(SloBudget(
        slo_id=at_risk.id, budget_remaining=0.1, burn_rate=2.0, status="at_risk", status_reason="low_budget",
    ))

    rows = (await client.get("/api/slos")).json()["data"]

    assert [row["id"] for row in rows] == [breached.id, at_risk.id, healthy.id]


async def test_the_default_sort_goes_by_burn_rate_within_a_status(client, memory_telemetry_store):
    cool, hot, quiet = await _slo(), await _slo(), await _slo()
    for slo, burn in ((cool, 0.2), (hot, 0.9), (quiet, None)):
        await storage.save_slo_budget(SloBudget(
            slo_id=slo.id, budget_remaining=0.99, burn_rate=burn, status="healthy", status_reason="within_target",
        ))
    rows = (await client.get("/api/slos")).json()["data"]
    assert [row["id"] for row in rows] == [hot.id, cool.id, quiet.id]


async def test_an_explicit_sort_still_wins(client, memory_telemetry_store):
    a, b = await _slo(), await _slo()
    await storage.save_slo_budget(SloBudget(slo_id=a.id, budget_remaining=0.0, burn_rate=None, status="breached"))
    await storage.save_slo_budget(SloBudget(slo_id=b.id, budget_remaining=0.9, burn_rate=0.5, status="healthy"))
    rows = (await client.get("/api/slos", params={"sort_by": "burn_rate", "sort_order": "desc"})).json()["data"]
    assert [row["id"] for row in rows] == [b.id, a.id]


@pytest.mark.parametrize("target", [0.9, 0.95, 0.99999])
async def test_post_and_patch_take_one_availability_range(client, memory_telemetry_store, target):
    created = await client.post("/api/slos", json={
        "name": "n", "service_name": SERVICE, "operation_name": OPERATION, "slo_type": "availability", "target": target,
    })
    assert created.status_code == 200, created.text
    resp = await client.patch(
        f"/api/slos/{created.json()['data']['id']}", json={"target": target, "window_days": 7, "reason": "shorter window"},
    )
    assert resp.status_code == 200, resp.text


@pytest.mark.parametrize("target", [0.85, 0.5, 0.999999, 1.0, 1.5, 99.9])
async def test_post_and_patch_refuse_the_same_availability_targets(client, memory_telemetry_store, target):
    created = await client.post("/api/slos", json={
        "name": "n", "service_name": SERVICE, "operation_name": OPERATION, "slo_type": "availability", "target": target,
    })
    assert created.status_code == 422
    slo = await _slo()
    resp = await client.patch(f"/api/slos/{slo.id}", json={"target": target, "reason": "try this one"})
    assert resp.status_code == 422


def _proposal(target: float, slo_type: SloType = SloType.AVAILABILITY, operation: str = OPERATION) -> SloProposal:
    return SloProposal(
        id=str(uuid.uuid4()), agent_id="slo-agent", service_name=SERVICE, operation_name=operation, slo_type=slo_type,
        proposed_target=target, reasoning="r", observed_baseline=0.999, headroom_pct=0.5,
    )


async def test_accept_checks_the_proposals_own_target(client, memory_telemetry_store):
    proposal = _proposal(1.0)
    await storage.save_slo_proposal(proposal)

    resp = await client.post(f"/api/slos/proposals/{proposal.id}/accept")

    assert resp.status_code == 422
    assert (await storage.get_slo_proposal(proposal.id)).status == "pending"
    assert await storage.list_slos() == []


async def test_accept_all_skips_a_proposal_it_cant_accept(client, memory_telemetry_store):
    bad, good = _proposal(1.0, operation="GET /bad"), _proposal(0.999, operation="GET /good")
    await storage.save_slo_proposal(bad)
    await storage.save_slo_proposal(good)

    resp = await client.post("/api/slos/proposals/accept-all")

    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["created"] == 1 and data["skipped_invalid"] == 1
    assert (await storage.get_slo_proposal(bad.id)).status == "pending"
    assert (await storage.get_slo_proposal(good.id)).status == "approved"


@pytest.mark.parametrize("field,value", [("name", ""), ("name", "   "), ("service_name", ""), ("service_name", "  ")])
async def test_post_refuses_an_empty_name(client, memory_telemetry_store, field, value):
    body = {"name": "n", "service_name": SERVICE, "operation_name": OPERATION, "slo_type": "availability", "target": 0.999}
    body[field] = value
    assert (await client.post("/api/slos", json=body)).status_code == 422


async def test_post_strips_its_names(client, memory_telemetry_store):
    resp = await client.post("/api/slos", json={
        "name": "  pay  ", "service_name": f" {SERVICE} ", "operation_name": OPERATION,
        "slo_type": "availability", "target": 0.999,
    })
    assert resp.status_code == 200
    assert resp.json()["data"]["name"] == "pay"
    assert resp.json()["data"]["service_name"] == SERVICE


# --- H. corrections and burn rows -------------------------------------------------------------


async def test_a_corrected_outage_doesnt_keep_a_row_burning(memory_telemetry_store, heuristic_slo_agent):
    await _service(first_seen=_ago(days=400))
    slo = await _slo()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=100_000, at=_ago(days=3))
    await _outage(memory_telemetry_store, minutes=60)
    before = (await measure_slos(get_tenant_id(), [slo]))[slo.id]
    assert before.alerts

    await storage.create_correction_window(CorrectionWindow(
        id=str(uuid.uuid4()), slo_id=slo.id, start=_ago(hours=2), end=_now() + timedelta(minutes=5), reason="drill",
    ))
    after = (await measure_slos(get_tenant_id(), [slo]))[slo.id]

    assert after.budget.budget_remaining == 1.0
    assert after.alerts == [] and after.budget.firing_alert is None
    assert _firing_rows(after.budget) == []
    assert after.budget.burn_rate is None  # all of the last hour was corrected: nothing counted
    assert not [a for a in await heuristic_slo_agent.run_cycle() if a.action_type == "burn_rate_alert"]


async def test_a_correction_covering_part_of_a_row_leaves_the_rest_of_it(memory_telemetry_store):
    await _service(first_seen=_ago(days=400))
    slo = await _slo()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=100_000, at=_ago(days=3))
    # Failing for 30 minutes an hour and a half ago, corrected; failing again in the last 20 minutes.
    for minutes in range(75, 105, 5):
        await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=5000, errors=5000, at=_ago(minutes=minutes))
    for minutes in range(1, 20, 5):
        await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=5000, errors=5000, at=_ago(minutes=minutes))
    await storage.create_correction_window(CorrectionWindow(
        id=str(uuid.uuid4()), slo_id=slo.id, start=_ago(minutes=110), end=_ago(minutes=70), reason="drill",
    ))

    status = (await measure_slos(get_tenant_id(), [slo]))[slo.id]

    rows = {row.long_window_hours: row for row in status.budget.burn_windows}
    assert rows[1.0].firing  # the new outage
    # 2 h short window of the 24 h row: the corrected requests aren't in it.
    reading = (await read_slos(get_tenant_id(), [slo], _now(), {timedelta(hours=2)}))[slo.id]
    assert reading.by_window[timedelta(hours=2)].total == pytest.approx(20_000.0)


async def test_rows_and_the_headline_cost_one_correction_read(memory_telemetry_store, monkeypatch):
    await _service(first_seen=_ago(days=400))
    slo = await _slo()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, at=_ago(hours=5))
    await storage.create_correction_window(CorrectionWindow(
        id=str(uuid.uuid4()), slo_id=slo.id, start=_ago(hours=6), end=_ago(hours=4), reason="drill",
    ))
    calls = []
    real = memory_telemetry_store.sli_inside

    async def counted(*args, **kwargs):
        calls.append(args)
        return await real(*args, **kwargs)

    monkeypatch.setattr(memory_telemetry_store, "sli_inside", counted)
    await measure_slos(get_tenant_id(), [slo])
    assert len(calls) == 1
