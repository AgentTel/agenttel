"""The telemetry store contract: every store must pass every test here.

Each test runs
against each store (in-memory, Postgres and ClickHouse) under fresh tenant
ids, so tests never see each other's data.

    store fixture ──▶ memory | postgres | clickhouse (testcontainers; CI: service containers)
    tenant ids ─────▶ test_<random> per test, A and B for isolation checks
    times ──────────▶ relative to now, minute-aligned (minute resolution)
    late_store_clock ▶ the test's now, off the hour, and every store's clock a few ms after it, as a
                       store's is when it reads it after the caller read the time its range was
                       built from (store_clock moves the stores' clocks anywhere)
"""

from __future__ import annotations

import math
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents.error_budget import ErrorBudgetAgent
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentConfig, AgentStatus
from agenttel_server.models.drill import StoredSpans
from agenttel_server.models.service import (
    ENTRY_ROOT_SPAN_KIND,
    NON_ENTRY_SPAN_KINDS,
    Service,
    is_deciding_span,
    is_entry_span,
)
from agenttel_server.models.slo import CorrectionWindow, SloBudget, SloDefinition, SloType
from agenttel_server.models.telemetry_store import (
    MAX_K8S_EVENT_COUNT,
    K8sEvent,
    K8sEventQuery,
    K8sMetricPoint,
    K8sMetricQuery,
    K8sMetricValues,
    K8sPodQuery,
    K8sSeriesQuery,
    K8sWorkloadEventQuery,
    LogQuery,
    LogRecord,
    MetricPoint,
    OperationKey,
    OperationSeries,
    RetentionSettings,
    ServiceClusterQuery,
    SliBreakdown,
    SliBucket,
    SliRank,
    SliSeries,
    SliSet,
    SpanCount,
    SpanGroupBy,
    SpanOrder,
    SpanQuery,
    SpanRecord,
    TraceQuery,
)
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.drill import (
    Pin,
    held_traces,
    limited_by,
    open_cell,
    open_tail,
    raw_window,
)
from agenttel_server.platform.metrics import metrics_aggregator
from agenttel_server.platform.report import build_report
from agenttel_server.platform.service_summary import services_traffic
from agenttel_server.platform.slo.charts import budget_history
from agenttel_server.platform.slo.definition import bad_spans, sli_counts
from agenttel_server.platform.slo.measure import WARMUP, measure_slos
from agenttel_server.platform.slo.moment import budget_at, peak_burn
from agenttel_server.platform.slo.reads import (
    baseline_counts,
    baseline_histories,
    baseline_windows,
    budget_series,
    burn_series,
    hourly_counts,
    read_slos,
    recent_volume,
    sli_points,
    supposing,
)
from agenttel_server.platform.slo.reads import sli_window as reads_sli_window
from agenttel_server.platform.slo.windows import Counts, WindowWalk, budget_remaining
from agenttel_server.platform.telemetry_store import base as base_module
from agenttel_server.platform.telemetry_store import histogram, telemetry_store
from agenttel_server.platform.telemetry_store import memory as memory_module
from agenttel_server.platform.telemetry_store import postgres as postgres_module
from agenttel_server.platform.telemetry_store import series as series_module
from agenttel_server.platform.telemetry_store.base import (
    DRILL_SPANS_SECONDS,
    MAX_BREAKDOWN_BUCKETS,
    MAX_BREAKDOWN_OPERATIONS,
    MAX_K8S_EVENT_REASONS,
    MAX_K8S_EVENTS,
    MAX_K8S_METRIC_NAMES,
    MAX_K8S_SERIES,
    MAX_KEYS_PER_CALL,
    MAX_SPAN_COUNT,
    TelemetryQueryLimitError,
    TelemetryRequestError,
    TelemetryStoreUnavailableError,
)
from agenttel_server.platform.telemetry_store.clickhouse import queries as clickhouse_queries
from agenttel_server.platform.telemetry_store.clickhouse import store as clickhouse_module
from agenttel_server.platform.telemetry_store.memory import MemoryTelemetryStore
from agenttel_server.platform.telemetry_store.postgres import PostgresTelemetryStore
from agenttel_server.platform.telemetry_store.series import (
    HOUR,
    MINUTE,
    ceil_to,
    floor_to,
    plan_series,
)
from agenttel_server.platform.telemetry_store.traces import status_of
from agenttel_server.platform.time_range import parse_time_range
from tests.telemetry_store.status_cases import STATUS_CASES, codes

STORES = ["memory", "postgres", "clickhouse"]


@pytest.fixture
async def _clickhouse_for_test(clickhouse_store):
    yield clickhouse_store
    # The session's store: put back the default retention (and op_latest's TTL) a test may have changed.
    await clickhouse_store.apply_retention(RetentionSettings())


@pytest.fixture(params=STORES)
def store(request):
    # Sync, so the async session fixtures behind it are set up outside a running loop.
    if request.param == "memory":
        return MemoryTelemetryStore()
    if request.param == "postgres":
        return PostgresTelemetryStore(request.getfixturevalue("_pg_storage"), build_index=False)
    return request.getfixturevalue("_clickhouse_for_test")


def _tenant() -> str:
    return f"test_{uuid.uuid4().hex[:8]}"


def _base() -> datetime:
    """A minute-aligned time two hours ago: minute resolution, nothing from the future."""
    return floor_to(datetime.now(timezone.utc) - timedelta(hours=2), HOUR)


def _span(
    service: str,
    operation: str,
    end: datetime,
    duration_ms: float = 100.0,
    *,
    error: bool = False,
    weight: float = 1.0,
    trace_id: str | None = None,
    span_id: str | None = None,
    parent: str = "",
    attributes: dict | None = None,
    resource: dict | None = None,
    kind: str = "INTERNAL",
) -> SpanRecord:
    return SpanRecord(
        trace_id=trace_id or uuid.uuid4().hex,
        span_id=span_id or uuid.uuid4().hex[:16],
        parent_span_id=parent,
        service_name=service,
        operation_name=operation,
        span_kind=kind,
        start_time=end - timedelta(milliseconds=duration_ms),
        end_time=end,
        duration_ms=duration_ms,
        status_code=2 if error else 1,
        is_error=error,
        sample_weight=weight,
        attributes=attributes or {},
        resource_attributes=resource or {},
    )


def _exact(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[math.ceil(q * len(ordered)) - 1]


# --- writes and read-back -----------------------------------------------------------


async def test_spans_round_trip_with_read_back_types(store):
    tenant, base = _tenant(), _base()
    span = _span(
        "svc", "GET /pay", base + timedelta(seconds=5), 42.5, error=True, weight=2.0,
        attributes={"s": "x", "b": False, "i": 500, "f": 1.5, "arr": [1, 2], "none": None},
        resource={"service.version": "1.2.3"},
    )
    # An event's time comes back as the string ingest wrote: the span panel reads it.
    span.events = [{
        "name": "exception", "time": "2026-11-10T09:00:01.500000+00:00",
        "attributes": {"exception.message": "boom"},
    }]
    span.status_message = "payment failed"
    await store.write_spans(tenant, [span])

    [got] = await store.get_trace(tenant, span.trace_id)
    assert got.span_id == span.span_id and got.duration_ms == 42.5
    assert got.attributes == {"s": "x", "b": False, "i": 500, "f": 1.5, "arr": "[1,2]"}
    assert got.attributes["b"] is False
    assert got.resource_attributes == {"service.version": "1.2.3"}
    assert got.events == span.events
    assert got.is_error and got.sample_weight == 2.0 and got.status_message == "payment failed"
    assert await store.get_trace(tenant, "no-such-trace") == []


# --- sli_series -------------------------------------------------------------------


async def test_minute_buckets_match_hand_computed_values(store):
    tenant, base = _tenant(), _base()
    first = [10.0, 20.0, 30.0, 400.0]
    await store.write_spans(tenant, [
        *[_span("svc", "op", base + timedelta(seconds=10 + i), d, error=(i == 3))
          for i, d in enumerate(first)],
        _span("svc", "op", base + timedelta(minutes=1, seconds=5), 50.0),
        _span("svc", "op", base + timedelta(minutes=1, seconds=6), 60.0),
    ])
    key = OperationKey("svc", "op")
    series = (await store.sli_series(tenant, [key], base, base + timedelta(minutes=3), MINUTE))[key]

    assert series.step == MINUTE
    assert [b.start for b in series.buckets] == [base + timedelta(minutes=i) for i in range(3)]
    assert [b.total for b in series.buckets] == [4.0, 2.0, 0.0]
    assert [b.errors for b in series.buckets] == [1.0, 0.0, 0.0]
    assert series.buckets[0].latency_p99_ms == pytest.approx(_exact(first, 0.99), rel=0.025)
    assert series.buckets[2].latency_p99_ms is None


async def test_larger_steps_merge_minutes(store):
    tenant, base = _tenant(), _base()
    durations = [float(5 * (i + 1)) for i in range(30)]
    await store.write_spans(tenant, [
        _span("svc", "op", base + timedelta(minutes=i), d) for i, d in enumerate(durations)
    ])
    key = OperationKey("svc", "op")
    five = (await store.sli_series(tenant, [key], base, base + timedelta(minutes=30), timedelta(minutes=5)))[key]
    hour = (await store.sli_series(tenant, [key], base, base + timedelta(hours=1), HOUR))[key]

    assert five.step == timedelta(minutes=5)
    assert [b.total for b in five.buckets] == [5.0] * 6
    assert [b.total for b in hour.buckets] == [30.0]
    assert hour.buckets[0].latency_p99_ms == pytest.approx(_exact(durations, 0.99), rel=0.025)


async def test_a_window_p99_is_merged_not_averaged(store):
    tenant, base = _tenant(), _base()
    await store.write_spans(tenant, [
        *[_span("svc", "op", base + timedelta(seconds=i % 50), 100.0) for i in range(100)],
        *[_span("svc", "op", base + timedelta(minutes=1, seconds=i % 50), 1000.0) for i in range(100)],
    ])
    key = OperationKey("svc", "op")
    window = (await store.sli_series(tenant, [key], base, base + timedelta(minutes=2), timedelta(minutes=2)))[key]
    [bucket] = window.buckets
    assert bucket.total == 200.0
    assert bucket.latency_p99_ms == pytest.approx(1000.0, rel=0.025)  # an average would say 550


async def test_series_are_dense_and_unknown_keys_come_back_empty(store):
    tenant, base = _tenant(), _base()
    await store.write_spans(tenant, [_span("svc", "op", base + timedelta(minutes=1))])
    known, unknown = OperationKey("svc", "op"), OperationKey("ghost", "op")
    result = await store.sli_series(tenant, [known, unknown], base, base + timedelta(minutes=4), MINUTE)

    assert [b.total for b in result[known].buckets] == [0.0, 1.0, 0.0, 0.0]
    assert len(result[unknown].buckets) == 4
    assert all(b.total == 0.0 and b.latency_p99_ms is None for b in result[unknown].buckets)


async def test_whole_service_key_sums_operations_and_p50_on_request(store):
    tenant, base = _tenant(), _base()
    await store.write_spans(tenant, [
        _span("svc", "a", base + timedelta(seconds=1), 10.0),
        _span("svc", "b", base + timedelta(seconds=2), 20.0, error=True),
        _span("other", "a", base + timedelta(seconds=3), 30.0),
    ])
    key = OperationKey("svc", None)
    [bucket] = (await store.sli_series(tenant, [key], base, base + MINUTE, MINUTE, with_p50=True))[key].buckets
    assert (bucket.total, bucket.errors) == (2.0, 1.0)
    assert bucket.latency_p50_ms == pytest.approx(10.0, rel=0.025)

    plain = (await store.sli_series(tenant, [key], base, base + MINUTE, MINUTE))[key].buckets[0]
    assert plain.latency_p50_ms is None


async def test_latency_histograms_come_back_only_when_asked(store):
    tenant, base = _tenant(), _base()
    await store.write_spans(tenant, [_span("svc", "op", base + timedelta(seconds=1), 10.0)])
    key, quiet = OperationKey("svc", "op"), OperationKey("svc", "quiet")
    expected = {histogram.bucket_index(10.0): 1.0}

    series = await store.sli_series(tenant, [key], base, base + 2 * MINUTE, MINUTE, with_latency=True)
    full, empty = series[key].buckets
    assert full.latency == expected
    assert empty.latency == {}  # asked, and no requests: not the None of not asked
    plain = (await store.sli_series(tenant, [key], base, base + 2 * MINUTE, MINUTE))[key].buckets
    assert [b.latency for b in plain] == [None, None]

    window = await store.sli_window(tenant, [key, quiet], base, base + MINUTE, with_latency=True)
    assert window[key].latency == expected
    assert window[quiet].latency == {}
    assert (await store.sli_window(tenant, [key], base, base + MINUTE))[key].latency is None

    [inside] = (await store.sli_inside(tenant, [key], base, base + MINUTE, with_latency=True))[key]
    assert inside.latency == expected
    [inside] = (await store.sli_inside(tenant, [key], base, base + MINUTE))[key]
    assert inside.latency is None


async def test_latency_merges_minutes_to_the_step_and_operations_to_the_service(store):
    tenant, base = _tenant(), _base()
    await store.write_spans(tenant, [
        _span("svc", "a", base + timedelta(seconds=10), 10.0, weight=2.0),
        _span("svc", "a", base + timedelta(minutes=1), 100.0, error=True, weight=3.0),
        _span("svc", "b", base + timedelta(minutes=3), 100.0, weight=5.0),
        _span("svc", "b", base + timedelta(minutes=4, seconds=59), 1000.0, weight=1.0),
        _span("svc", "a", base + timedelta(minutes=5), 1000.0, weight=7.0),
    ])
    fast, middle, slow = histogram.bucket_index(10.0), histogram.bucket_index(100.0), histogram.bucket_index(1000.0)
    whole, only_a = OperationKey("svc", None), OperationKey("svc", "a")

    series = await store.sli_series(
        tenant, [whole, only_a], base, base + timedelta(minutes=10), timedelta(minutes=5), with_latency=True,
    )
    first, second = series[whole].buckets
    assert first.latency == {fast: 2.0, middle: 8.0, slow: 1.0}
    assert second.latency == {slow: 7.0}
    assert series[only_a].buckets[0].latency == {fast: 2.0, middle: 3.0}
    assert [sum(b.latency.values()) for b in series[whole].buckets] == [b.total for b in series[whole].buckets]

    window = (await store.sli_window(tenant, [whole], base, base + timedelta(minutes=10), with_latency=True))[whole]
    assert window.latency == {fast: 2.0, middle: 8.0, slow: 8.0}
    assert sum(window.latency.values()) == window.total


async def test_a_request_in_the_thresholds_bucket_is_not_slow_on_any_store(store):
    tenant, base = _tenant(), _base()
    await store.write_spans(tenant, [
        _span("svc", "op", base + timedelta(seconds=1), 290.0, weight=1.0),
        _span("svc", "op", base + timedelta(seconds=2), 300.0, weight=2.0),  # exactly the threshold
        _span("svc", "op", base + timedelta(seconds=3), 304.0, weight=4.0),  # over it, in its bucket
        _span("svc", "op", base + timedelta(seconds=4), 305.0, weight=8.0),  # the next bucket
    ])
    key = OperationKey("svc", "op")
    window = (await store.sli_window(tenant, [key], base, base + MINUTE, with_latency=True))[key]
    assert histogram.weight_above(window.latency, 300.0) == 8.0
    assert histogram.weight_above(window.latency, 304.0) == 8.0


async def test_old_ranges_use_hourly_buckets(store):
    tenant = _tenant()
    start = floor_to(datetime.now(timezone.utc) - timedelta(days=10), HOUR)
    await store.write_spans(tenant, [_span("svc", "op", start + timedelta(minutes=90))])
    key = OperationKey("svc", "op")
    series = (await store.sli_series(tenant, [key], start, start + timedelta(hours=3), MINUTE))[key]
    assert series.step == HOUR
    assert [b.total for b in series.buckets] == [0.0, 1.0, 0.0]


async def test_counts_are_sums_of_sampling_weights(store):
    tenant, base = _tenant(), _base()
    await store.write_spans(tenant, [
        *[_span("svc", "op", base + timedelta(seconds=i), 10.0, weight=10.0) for i in range(9)],
        _span("svc", "op", base + timedelta(seconds=20), 1000.0, error=True, weight=10.0),
    ])
    key = OperationKey("svc", "op")
    [bucket] = (await store.sli_series(tenant, [key], base, base + MINUTE, MINUTE))[key].buckets
    assert (bucket.total, bucket.errors) == (100.0, 10.0)
    assert bucket.latency_p99_ms == pytest.approx(1000.0, rel=0.025)


# --- sli_window --------------------------------------------------------------------


async def test_a_window_counts_from_its_start_not_from_the_previous_boundary(store):
    """"The last hour" at :20 past covers 60 minutes, not the 80 since the hour began."""
    tenant = _tenant()
    now = floor_to(datetime.now(timezone.utc), MINUTE)
    start = now - timedelta(hours=1)
    await store.write_spans(tenant, [
        _span("svc", "op", start - timedelta(minutes=10), 10.0),  # before the window
        _span("svc", "op", start + timedelta(seconds=30), 20.0),
        _span("svc", "op", now - timedelta(minutes=1), 30.0, error=True),
    ])
    key = OperationKey("svc", "op")
    bucket = (await store.sli_window(tenant, [key], start, now))[key]
    assert bucket.start == start
    assert (bucket.total, bucket.errors) == (2.0, 1.0)


async def test_a_window_merges_p99_and_sums_services(store):
    tenant, base = _tenant(), _base()
    await store.write_spans(tenant, [
        *[_span("svc", "a", base + timedelta(minutes=i % 30), 100.0) for i in range(100)],
        *[_span("svc", "b", base + timedelta(minutes=30 + i % 30), 1000.0) for i in range(100)],
    ])
    window = await store.sli_window(
        tenant, [OperationKey("svc", "a"), OperationKey("svc", None)],
        base + timedelta(seconds=7), base + timedelta(hours=1), with_p50=True,
    )
    whole = window[OperationKey("svc", None)]
    assert whole.total == 200.0
    assert whole.latency_p99_ms == pytest.approx(1000.0, rel=0.025)  # an average of per-op p99s would say 550
    assert whole.latency_p50_ms == pytest.approx(100.0, rel=0.025)
    assert window[OperationKey("svc", "a")].total == 100.0


async def test_a_window_reports_where_the_data_starts_after_retention(store):
    tenant = _tenant()
    now = datetime.now(timezone.utc)
    await store.write_spans(tenant, [_span("svc", "op", now - timedelta(days=2))])
    # Every tier holds 7 days: raw spans (Postgres, memory) and the rollups (ClickHouse).
    await store.apply_retention(RetentionSettings(
        raw_days=7, log_days=30, minute_rollup_days=7, hourly_rollup_days=7,
    ))
    key = OperationKey("svc", "op")
    bucket = (await store.sli_window(tenant, [key], now - timedelta(days=30), now))[key]
    # The store holds 7 days, so a 30-day window starts at the first whole hour it still covers.
    assert now - timedelta(days=7) <= bucket.start <= now - timedelta(days=7) + HOUR
    assert bucket.total == 1.0


# --- one read, one clock: a range is planned against the now it was built from ---------------------

LATE = timedelta(milliseconds=5)


class StoreClock:
    """What every store's clock, and the shared plan's, reads (``store_clock``): the time, moved."""

    def __init__(self) -> None:
        self.offset = timedelta(0)

    def run_from(self, at: datetime) -> None:
        """The stores' clocks read ``at`` from here on, and run on from it."""
        self.offset = at - datetime.now(timezone.utc)


@pytest.fixture
def store_clock(monkeypatch) -> StoreClock:
    clock = StoreClock()
    real = datetime

    class Moved(real):
        @classmethod
        def now(cls, tz=None):
            return real.now(tz) + clock.offset

    for module in (base_module, memory_module, postgres_module, series_module, clickhouse_module):
        monkeypatch.setattr(module, "datetime", Moved)
    return clock


OFF_THE_HOUR = timedelta(minutes=5)


def _off_the_hour() -> datetime:
    """Now, or a few minutes on, at least OFF_THE_HOUR from a whole hour: a 7-day window from it starts that
    far from one, so a read in whole hours counts the minutes before it, and one starting at the next whole
    hour leaves out those after it, whatever minute the test runs in. (At minute :00 or :01, a wall-clock now
    hid both.) Never before now: ClickHouse's retention run drops a table's day once all of it is past the
    retention by its own clock, so a now in the past would see data at its 7-day edge go."""
    now = datetime.now(timezone.utc)
    hour = floor_to(now, HOUR)
    if now - hour < OFF_THE_HOUR:
        return hour + OFF_THE_HOUR + timedelta(seconds=15)
    if now - hour > HOUR - OFF_THE_HOUR:
        return hour + HOUR + OFF_THE_HOUR + timedelta(seconds=15)
    return now


def _next_at(minute: int, second: float) -> datetime:
    """The first moment at this minute and second of an hour at least a minute from now, for a case pinned to
    a second of a minute. Worked out when the case runs: a moment gone by the time it got there would be in the
    past. Never before now: ClickHouse's retention run drops a table's day once all of it is past the
    retention by its own clock, so a now in the past would see data at its 7-day edge go."""
    soon = datetime.now(timezone.utc) + MINUTE
    at = floor_to(soon, HOUR) + timedelta(minutes=minute, seconds=second)
    return at if at >= soon else at + HOUR


@pytest.fixture
def late_store_clock(store_clock) -> datetime:
    """The test's now, off the hour, with every store's clock running from LATE after it. A store reading its
    own clock after the caller built [now − 7 d, now) found the start just over 7 days back: whole hours."""
    now = _off_the_hour()
    store_clock.run_from(now + LATE)
    return now


def _at_the_edge(service: str, now: datetime, operation: str = "op") -> list[SpanRecord]:
    """100 failures 2 minutes older than 7 days, 3 that are 2 minutes younger, 10 good requests a minute ago."""
    edge = now - timedelta(days=7)
    return [
        _span(service, operation, edge - timedelta(minutes=2), error=True, weight=100.0),
        _span(service, operation, edge + timedelta(minutes=2), error=True, weight=3.0),
        _span(service, operation, now - timedelta(minutes=1), weight=10.0),
    ]


async def test_a_7_day_window_reads_minutes_from_7_days_before_the_callers_now(store, late_store_clock):
    """Planned against the store's clock, a moment later, [now − 7 d, now) read whole hours from up to
    59 minutes before it. Against the caller's now it reads minutes, from 7 days back."""
    tenant, now = _tenant(), late_store_clock
    edge, key = now - timedelta(days=7), OperationKey("svc", "op")
    await store.write_spans(tenant, _at_the_edge("svc", now))

    bucket = (await store.sli_window(tenant, [key], edge, now, now=now))[key]

    assert bucket.start == floor_to(edge, MINUTE)
    assert (bucket.total, bucket.errors) == (13.0, 3.0)  # not the 100 failures 2 minutes past it
    assert await store.sli_window_start(edge, now, now=now) == bucket.start


async def test_a_7_day_window_on_a_store_keeping_7_days_leaves_none_of_its_minutes_out(store, late_store_clock):
    """Postgres keeps raw spans 7 days by default. Its horizon, a moment past the window's start, took
    the window to the next whole hour, leaving up to 59 minutes of it out. As of the caller's now the
    horizon is the window's start, and the window starts at the first whole minute after it."""
    tenant, now = _tenant(), late_store_clock
    edge, key = now - timedelta(days=7), OperationKey("svc", "op")
    await store.write_spans(tenant, _at_the_edge("svc", now))
    await store.apply_retention(RetentionSettings(raw_days=7, log_days=30, minute_rollup_days=7, hourly_rollup_days=7))

    horizon = await store.sli_retention_horizon(now=now)
    bucket = (await store.sli_window(tenant, [key], edge, now, now=now))[key]

    if store.name == "memory":  # where its retention pass cut, a moment after the test's now
        assert edge < horizon < edge + timedelta(seconds=5)
    else:
        assert horizon == edge
    assert bucket.start == ceil_to(horizon, MINUTE) < edge + 2 * MINUTE
    assert (bucket.total, bucket.errors) == (13.0, 3.0)
    assert await store.sli_window_start(edge, now, now=now) == bucket.start


async def test_a_30_day_window_still_counts_whole_hours_from_the_hour_it_starts_in(store, late_store_clock):
    tenant, now = _tenant(), late_store_clock
    start, key = now - timedelta(days=30), OperationKey("svc", "op")
    hour = floor_to(start, HOUR)
    await store.write_spans(tenant, [
        _span("svc", "op", hour, error=True, weight=7.0),  # up to 59 minutes before the window, in its first hour
        _span("svc", "op", hour - timedelta(seconds=1), error=True, weight=100.0),  # the hour before
        _span("svc", "op", now - timedelta(minutes=1)),
    ])

    bucket = (await store.sli_window(tenant, [key], start, now, now=now))[key]

    assert bucket.start == hour == await store.sli_window_start(start, now, now=now)
    assert (bucket.total, bucket.errors) == (8.0, 7.0)


async def test_series_last_buckets_and_metric_points_from_7_days_back_read_minutes(store, late_store_clock):
    """sli_series, sli_last_bucket and metric_series plan as sli_window does, against the caller's now:
    what ``plan_series(..., now=now)`` says, whatever the store's clock. Planned on the store's clock, a
    moment later, they read hours. The requests read are at half past an hour, where their 10-minute
    bucket is never the hour's start, so the two plans differ at whatever minute the test runs. (A minute
    from now and 2 from the edge, they were in their hours' first 10 minutes in about 16 minutes of every
    hour, and a read on the store's clock passed.)"""
    tenant, now = _tenant(), late_store_clock
    edge, key, step = now - timedelta(days=7), OperationKey("svc", "op"), timedelta(minutes=10)
    spans = [
        _span("svc", "op", edge - timedelta(minutes=2), error=True, weight=100.0),  # before the window
        _span("svc", "op", ceil_to(edge, HOUR) + 30 * MINUTE, error=True, weight=3.0),  # in its first whole hour
        _span("svc", "op", floor_to(now, HOUR) - 30 * MINUTE, weight=10.0),  # in the hour before now's
    ]
    await store.write_spans(tenant, spans)
    points = [
        MetricPoint(service_name="svc", operation_name="op", metric_name="m", timestamp=span.end_time, value=1.0)
        for span in spans[1:]
    ]
    await store.write_metric_points(tenant, points)
    plan = plan_series(edge, now, step, now=now)
    on_the_stores_clock = plan_series(edge, now, step, now=now + LATE)
    assert on_the_stores_clock.resolution == HOUR
    assert all(on_the_stores_clock.bucket_of(s.end_time) != plan.bucket_of(s.end_time) for s in spans[1:])

    series = (await store.sli_series(tenant, [key], edge, now, step, now=now))[key]
    last = (await store.sli_last_bucket(tenant, [key], edge, now, step, now=now))[key]
    metric = await store.metric_series(tenant, "svc", "op", "m", edge, now, step, now=now)

    assert (plan.resolution, series.resolution, series.step, series.buckets[0].start) == (MINUTE, MINUTE, step, plan.start)
    assert sum(b.total for b in series.buckets) == sum(s.sample_weight for s in spans if plan.bucket_of(s.end_time))
    assert last == plan.bucket_of(spans[-1].end_time)
    assert [b.start for b in metric] == [plan.bucket_of(p.timestamp) for p in points]


async def test_a_7_day_budget_counts_what_its_window_holds(measured_on, late_store_clock):
    """EB-UC-01 at the window's edge: 2,000 failures 2 minutes older than a 7-day window spent its whole
    budget (0%, breached) when the store read the window in hours. They don't count; 30 two minutes
    inside it do. The SLO page's last budget point is the same figure."""
    now, service = late_store_clock, f"svc-{uuid.uuid4().hex[:8]}"
    edge = now - timedelta(days=7)
    await measured_on.write_spans(get_tenant_id(), [
        _span(service, "op", edge - timedelta(minutes=2), error=True, weight=2_000.0),
        _span(service, "op", edge + timedelta(minutes=2), error=True, weight=30.0),
        _span(service, "op", edge + timedelta(minutes=2), weight=99_970.0),
        _span(service, "op", now - timedelta(hours=1), error=True, weight=20.0),
    ])
    slo = SloDefinition(
        id=str(uuid.uuid4()), name="n", service_name=service, operation_name="op",
        slo_type=SloType.AVAILABILITY, target=0.999, window_days=7,
    )
    await storage.save_slo(slo)

    budget = (await measure_slos(get_tenant_id(), [slo], now))[slo.id].budget
    history = await budget_history(get_tenant_id(), slo, now)

    assert (budget.total, budget.bad, budget.covered_from) == (100_020.0, 50.0, None)
    assert budget.budget_remaining == history.points[-1].budget_remaining == round(1 - 50 / 100.02, 4)


async def _a_firing_7_day_budget(
    store, now: datetime, kept_days: int | None = None,
) -> tuple[SloDefinition, SloBudget, list[Counts]]:
    """A 7-day SLO burning at 30 on its 1-hour row, with 5,000 failures just before its window and 50 in
    its first part-hour: the SLO, its budget and its hours, as of ``now``."""
    service = f"svc-{uuid.uuid4().hex[:8]}"
    edge = now - timedelta(days=7)
    await storage.save_service(Service(name=service, first_seen=now - timedelta(days=60), last_seen=now))
    spans = [_span(service, "op", now - timedelta(hours=h, minutes=10), weight=1_000.0) for h in range(1, 167)]
    for i in range(12):  # the last hour, 3% failing: a burn of 30 fires the 14.4x row
        at = now - timedelta(minutes=5 * i, seconds=30)
        spans += [_span(service, "op", at, weight=97.0), _span(service, "op", at, error=True, weight=3.0)]
    spans.append(_span(service, "op", floor_to(edge, HOUR), error=True, weight=5_000.0))  # before the window
    spans.append(_span(service, "op", edge + 2 * MINUTE, error=True, weight=50.0))  # in its first part-hour
    await store.write_spans(get_tenant_id(), spans)
    if kept_days:
        await store.apply_retention(RetentionSettings(
            raw_days=kept_days, log_days=30, minute_rollup_days=kept_days, hourly_rollup_days=kept_days,
        ))
    slo = SloDefinition(
        id=str(uuid.uuid4()), name="n", service_name=service, operation_name="op",
        slo_type=SloType.AVAILABILITY, target=0.999, window_days=7, created_at=now - timedelta(days=30),
    )
    await storage.save_slo(slo)
    budget = (await measure_slos(get_tenant_id(), [slo], now))[slo.id].budget
    hours = (await hourly_counts(get_tenant_id(), [slo], now))[slo.id]
    return slo, budget, hours


def _last_hours_volume(now: datetime) -> float:
    """The last hour's 1,200 requests as requests an hour, over the time the 1-hour row's window holds."""
    return 1_200.0 / ((now - floor_to(now - HOUR, MINUTE)) / HOUR)


@pytest.mark.parametrize("kept_days", [None, 7], ids=["kept", "kept-7-days"])
async def test_a_7_day_forecast_walks_the_window_its_budget_counts(measured_on, late_store_clock, kept_days):
    """The hours a firing 7-day budget is walked forward by add up to the budget, the first holding just
    the part of an hour the window starts in. Read from the start of that hour, 5,000 failures before the
    window left the walk's first hour, though they were never in it: 49% left ran out in 145 hours, not 4,
    and what-if, which summed those hours, said it was spent. On a store keeping 7 days, the hours began
    at the next whole hour: the 50 failures in the window's first part-hour never left it."""
    now = late_store_clock
    edge = now - timedelta(days=7)
    slo, budget, hours = await _a_firing_7_day_budget(measured_on, now, kept_days)
    what_if = (await supposing(get_tenant_id(), slo, now))(30.0)
    window_start = await measured_on.sli_window_start(edge, now, now=now)

    assert (budget.total, budget.bad) == (167_250.0, 86.0)
    assert (sum(c.total for c in hours), sum(c.bad for c in hours)) == (budget.total, budget.bad)
    assert (hours[0].total, hours[0].bad) == (50.0, 50.0)
    assert hours[0].held == pytest.approx((ceil_to(edge, HOUR) - window_start) / HOUR)
    walk = WindowWalk(Counts(budget.total, budget.bad), hours, slo.objective)
    assert budget.firing_alert is not None
    # The 1-hour row's window starts at the whole minute, as every window read in minutes does: its hour holds the seconds before it too.
    assert budget.exhaustion_hours == pytest.approx(walk.hours_left(30.0, _last_hours_volume(now)), abs=0.1)
    assert budget.exhaustion_hours < 5
    assert what_if == walk.hours_left(30.0, recent_volume(hours)) > 0


@pytest.mark.parametrize("moment", [(7, 0.5), (7, 59.5)], ids=["early-in-a-minute", "late-in-a-minute"])
async def test_a_forecast_reads_a_rows_volume_over_the_minutes_its_window_holds(measured_on, store_clock, moment):
    """Late in a minute, a flat hour's 1,200 reads the forecast 0.1 h short. The 1-hour row's window starts
    at the whole minute before its hour, so the row's volume is its requests over the time that window
    holds, up to a minute more than an hour."""
    now = _next_at(*moment)
    store_clock.run_from(now + LATE)
    slo, budget, hours = await _a_firing_7_day_budget(measured_on, now)
    walk = WindowWalk(Counts(budget.total, budget.bad), hours, slo.objective)

    assert await measured_on.sli_window_start(now - HOUR, now, now=now) == floor_to(now - HOUR, MINUTE)
    assert budget.firing_alert is not None
    # Exact only at a pinned moment: the figure is rounded as the forecast rounds it, far from a 0.05 edge here.
    assert budget.exhaustion_hours == max(round(walk.hours_left(30.0, _last_hours_volume(now)), 1), 0.1)


async def test_a_7_day_report_counts_the_range_and_its_window_from_the_same_now(measured_on, late_store_clock):
    """The Report's default range ends at the now it was parsed with; its counts (R1) and the window
    budget at `to` (R4) are read as of that now, so neither counts what came before `from`."""
    now, service = late_store_clock, f"svc-{uuid.uuid4().hex[:8]}"
    edge = now - timedelta(days=7)
    await storage.save_service(Service(name=service, first_seen=now - timedelta(days=60), last_seen=now))
    await measured_on.write_spans(get_tenant_id(), [
        _span(service, "op", edge - timedelta(minutes=2), error=True, weight=2_000.0),
        _span(service, "op", edge + timedelta(minutes=2), weight=99_950.0),
        _span(service, "op", now - timedelta(hours=1), error=True, weight=50.0),
    ])
    slo = SloDefinition(
        id=str(uuid.uuid4()), name="n", service_name=service, operation_name="op",
        slo_type=SloType.AVAILABILITY, target=0.999, window_days=7, created_at=now - timedelta(days=30),
    )
    await storage.save_slo(slo)

    report = await build_report(parse_time_range(window="7d", now=now))

    row = next(r for r in report.slos if r.slo_id == slo.id)
    assert (row.requests, row.bad) == (100_000.0, 50.0)
    assert row.budget_used_in_range == pytest.approx(50 / 100.0)
    assert report.covered_from is None


FAR = 2 * HOUR  # how far the store's clock is moved from the caller's now, either way


async def _range_reads(store, tenant: str, key: OperationKey, now: datetime) -> dict[str, object]:
    """Every read of the store that plans against a time, each given ``now``."""
    edge = now - timedelta(days=7)
    month = now - timedelta(days=30)
    window = (await store.sli_window(tenant, [key], edge, now, now=now))[key]
    month_window = (await store.sli_window(tenant, [key], month, now, now=now))[key]
    series = (await store.sli_series(tenant, [key], edge, now, HOUR, now=now))[key]
    month_series = (await store.sli_series(tenant, [key], month, now, HOUR, now=now))[key]
    breakdown = await store.sli_breakdown(
        tenant, OperationKey(key.service_name, None), edge, now, HOUR, resolution=MINUTE, rank=SliRank(by="total"), now=now,
    )
    inside = (await store.sli_inside(tenant, [key], edge - 30 * MINUTE, edge + 150 * MINUTE, now=now))[key]
    metric = await store.metric_series(tenant, key.service_name, key.operation_name, "m", edge, now, HOUR, now=now)
    return {
        "sli_window": (window.start, window.total, window.errors, window.sli_set, window.entry_lookback_days),
        "sli_window (30 d)": (month_window.start, month_window.total, month_window.errors),
        "sli_window_start": await store.sli_window_start(edge, now, now=now),
        "sli_series": (series.resolution, [(b.start, b.total, b.errors) for b in series.buckets if b.total]),
        "sli_series (30 d)": (month_series.resolution, [(b.start, b.total) for b in month_series.buckets if b.total]),
        "sli_breakdown": [
            (row.operation, [(b.start, b.total, b.errors, b.uncounted) for b in row.buckets if b.total or b.uncounted])
            for row in breakdown.operations
        ],
        "sli_inside": [(b.start, b.total) for b in inside],
        "sli_first_request": (await store.sli_first_request(tenant, [key], now - timedelta(days=90), now, now=now))[key],
        "sli_last_bucket": (await store.sli_last_bucket(tenant, [key], edge, now, HOUR, now=now))[key],
        "sli_retention_horizon": await store.sli_retention_horizon(now=now),
        "sli_held_from": [await store.sli_held_from(resolution, now=now) for resolution in (MINUTE, HOUR)],
        "span_retention_horizon": await store.span_retention_horizon(now=now),
        "find_spans": _ids(await store.find_spans(
            tenant, SpanQuery(service_name=key.service_name, start=edge, end=now, limit=100), now=now,
        )),
        "find_spans (the last hour)": _ids(await store.find_spans(tenant, SpanQuery(service_name=key.service_name), now=now)),
        "count_spans": await store.count_spans(
            tenant, SpanQuery(service_name=key.service_name, start=edge, end=now), by=SpanGroupBy.STATUS, now=now,
        ),
        "metric_series": [(b.start, b.count) for b in metric],
        "history_start": await store.history_start(tenant, now=now),
    }


@pytest.mark.parametrize("kept_days", [None, 7], ids=["kept", "kept-7-days"])
async def test_a_read_given_now_answers_the_same_whatever_the_stores_clock(store, store_clock, kept_days):
    """Every read that plans against a time plans against the ``now`` it's given alone: its resolution,
    the retention horizon, the entry lookback and the history horizon. With the store's clock at the
    caller's now, then FAR ahead and FAR behind, each answers the same. The data sits an hour inside each
    horizon, where one moved FAR on would leave it out, and an hour outside, where one moved FAR back would
    take in what a day the retention run hasn't dropped yet still holds. A call out older than the key's first SERVER span is its first
    request only if a lookback moved past that span says the key counts every span."""
    tenant, now = _tenant(), _off_the_hour()
    store_clock.run_from(now)
    lookback = timedelta(days=kept_days or 90)  # a key's deciding spans: 90 days, or what retention keeps
    history = timedelta(days=kept_days or 395)  # ClickHouse's hourly rollup keeps 395 days by default
    edge, service = now - timedelta(days=7), "svc"
    key = OperationKey(service, "op")
    server = _span(service, "op", now - lookback + HOUR, weight=1.0, kind="SERVER")
    await store.write_spans(tenant, [
        _span(service, "op", now - history - HOUR, weight=128.0),
        _span(service, "op", now - history + HOUR, weight=64.0),
        server,
        _span(service, "op", now - lookback + MINUTE, weight=512.0, kind="CLIENT", parent=server.span_id),
        _span(service, "op", edge - 30 * MINUTE, weight=8.0),
        _span(service, "op", edge + 30 * MINUTE, weight=1.0),
        _span(service, "op", edge + 30 * MINUTE, weight=1000.0, kind="CLIENT", parent=server.span_id),
        _span(service, "op", edge + 90 * MINUTE, weight=2.0, error=True),
        _span(service, "op", now - 10 * MINUTE, weight=4.0),
        _span(service, "op", now - 10 * MINUTE, weight=1000.0, kind="CLIENT", parent=server.span_id),
    ])
    await store.write_metric_points(tenant, [
        MetricPoint(service_name=service, operation_name="op", metric_name="m", timestamp=at, value=1.0)
        for at in (edge - 30 * MINUTE, edge + 30 * MINUTE, edge + 90 * MINUTE, now - 10 * MINUTE)
    ])
    if kept_days:
        await store.apply_retention(RetentionSettings(
            raw_days=kept_days, log_days=30, minute_rollup_days=kept_days, hourly_rollup_days=kept_days,
        ))

    answers = {}
    for clock, offset in (("the caller's", timedelta(0)), ("ahead", FAR), ("behind", -FAR)):
        store_clock.run_from(now + offset)
        answers[clock] = await _range_reads(store, tenant, key, now)

    same = answers["the caller's"]
    # What it served, from the window's first whole minute: the 1,000 calls out under it don't count.
    in_window = 7.0 + (64.0 + 1.0 if kept_days else 0.0)  # at 7 days, the oldest span and the SERVER one are in it
    assert same["sli_window"] == (floor_to(edge, MINUTE) if not kept_days else same["sli_window_start"], in_window, 2.0, SliSet.SERVED, lookback.days)
    assert same["sli_first_request"] is not None and same["sli_first_request"] >= floor_to(now - lookback, HOUR)
    # The raw spans of the 7 days, and of the last hour: at 7 days the oldest span, the SERVER one and its call out too.
    assert (len(same["find_spans"]), len(same["find_spans (the last hour)"])) == (8 if kept_days else 5, 2)
    assert same["count_spans"].spans == len(same["find_spans"])
    for clock in ("ahead", "behind"):
        moved = {read: (answer, same[read]) for read, answer in answers[clock].items() if answer != same[read]}
        assert not moved, f"with the store's clock {clock}, these reads answered (moved, at the caller's): {moved}"


# --- an SLO's budget at a moment, and the peak hour ---------------------------------------------------


def _moment_slo(service: str, window_days: int = 30, *, created: datetime | None = None) -> SloDefinition:
    return SloDefinition(
        id=str(uuid.uuid4()), name="n", service_name=service, operation_name="op",
        slo_type=SloType.AVAILABILITY, target=0.999, window_days=window_days,
        **({"created_at": created} if created is not None else {}),
    )


def _good_days(service: str, before: datetime, days: int, weight: float) -> list[SpanRecord]:
    """Good requests, one span a day over ``days`` days before ``before``, the first ``days`` days back."""
    return [_span(service, "op", before - timedelta(days=days - d, hours=1), weight=weight) for d in range(days)]


async def test_a_30_day_budget_at_minute_37_is_what_get_budget_said_then(measured_on, store_clock):
    """GET /budget at minute 37 counted what had come by then. Read back later, the window [t − 30 d, t) in
    whole hours would take in the rest of that hour: the 40 failures at minute 50. The budget at t doesn't."""
    now = _off_the_hour()
    t = floor_to(now, HOUR) - 3 * HOUR + 37 * MINUTE
    service = f"svc-{uuid.uuid4().hex[:8]}"
    slo = _moment_slo(service, 30, created=t - timedelta(days=25))
    await storage.save_slo(slo)
    store_clock.run_from(t)
    await measured_on.write_spans(get_tenant_id(), [
        *_good_days(service, t, 20, 500.0),
        _span(service, "op", floor_to(t, HOUR) + 30 * MINUTE, error=True, weight=20.0),
    ])
    then = (await measure_slos(get_tenant_id(), [slo], t))[slo.id].budget

    store_clock.run_from(now)
    await measured_on.write_spans(get_tenant_id(), [
        _span(service, "op", floor_to(t, HOUR) + 50 * MINUTE, error=True, weight=40.0),
        _span(service, "op", t + HOUR, error=True, weight=30.0),
    ])
    at = await budget_at(get_tenant_id(), slo, t, now=now)

    assert (then.total, then.bad) == (10_020.0, 20.0)
    assert (at.total, at.bad, at.budget_remaining, at.covered_from) == (
        then.total, then.bad, then.budget_remaining, then.covered_from,
    )
    assert (at.has_data, at.at) == (True, t)


async def test_a_7_day_budget_at_a_past_moment_starts_at_the_hour_its_window_starts_in(measured_on, late_store_clock):
    """[t − 7 d, t) starts over 7 days back, so it reads whole hours from the hour it starts in: 50 failures
    2 minutes before it count. Its end is exact: 30 failures 10 minutes after t don't."""
    now = late_store_clock
    t = floor_to(now, HOUR) - 2 * HOUR + 37 * MINUTE
    service = f"svc-{uuid.uuid4().hex[:8]}"
    slo = _moment_slo(service, 7)
    await storage.save_slo(slo)
    await measured_on.write_spans(get_tenant_id(), [
        _span(service, "op", t - timedelta(days=7, minutes=2), error=True, weight=50.0),
        _span(service, "op", t - timedelta(days=3), weight=200.0),
        _span(service, "op", t + 10 * MINUTE, error=True, weight=30.0),
    ])

    at = await budget_at(get_tenant_id(), slo, t, now=now)

    assert floor_to(t - timedelta(days=7, minutes=2), HOUR) == floor_to(t - timedelta(days=7), HOUR)
    assert (at.total, at.bad, at.has_data) == (250.0, 50.0, True)


@pytest.mark.parametrize("window_days", [7, 30])
async def test_the_budget_at_now_is_get_budgets(measured_on, late_store_clock, window_days):
    """The data of the 7-day budget case above: at now, budget_at says what GET /budget says."""
    now, service = late_store_clock, f"svc-{uuid.uuid4().hex[:8]}"
    edge = now - timedelta(days=7)
    await measured_on.write_spans(get_tenant_id(), [
        _span(service, "op", edge - timedelta(minutes=2), error=True, weight=2_000.0),
        _span(service, "op", edge + timedelta(minutes=2), error=True, weight=30.0),
        _span(service, "op", edge + timedelta(minutes=2), weight=99_970.0),
        _span(service, "op", now - timedelta(hours=1), error=True, weight=20.0),
    ])
    slo = _moment_slo(service, window_days)
    await storage.save_slo(slo)

    budget = (await measure_slos(get_tenant_id(), [slo], now))[slo.id].budget
    at = await budget_at(get_tenant_id(), slo, now, now=now)

    assert (at.total, at.bad, at.budget_remaining, at.sli, at.allowed_bad, at.covered_from, at.has_data) == (
        budget.total, budget.bad, budget.budget_remaining, budget.sli, budget.allowed_bad, budget.covered_from,
        budget.has_data,
    )
    if window_days == 7:
        assert at.bad == 50.0  # not the 2,000 failures 2 minutes outside the window


async def test_budget_at_and_get_budget_agree_on_three_requests(measured_on, late_store_clock):
    """Whatever the rule for No data, budget_at has GET /budget's, and a budget only with data."""
    now, service = late_store_clock, f"svc-{uuid.uuid4().hex[:8]}"
    await measured_on.write_spans(get_tenant_id(), [
        _span(service, "op", now - timedelta(days=2)),
        _span(service, "op", now - timedelta(days=1)),
        _span(service, "op", now - timedelta(hours=1), error=True),
    ])
    slo = _moment_slo(service, 30)
    await storage.save_slo(slo)

    budget = (await measure_slos(get_tenant_id(), [slo], now))[slo.id].budget
    at = await budget_at(get_tenant_id(), slo, now, now=now)

    assert at.has_data == budget.has_data
    assert (at.budget_remaining is None) == (not at.has_data)
    assert (at.sli is None) == (not at.has_data)


async def test_no_requests_at_a_moment_is_no_data_never_a_full_budget(measured_on, late_store_clock):
    now = late_store_clock
    t = floor_to(now, HOUR) - 5 * HOUR + 37 * MINUTE
    later, earlier = f"svc-{uuid.uuid4().hex[:8]}", f"svc-{uuid.uuid4().hex[:8]}"
    await measured_on.write_spans(get_tenant_id(), [
        _span(later, "op", now - HOUR, weight=150.0),  # all after t
        _span(earlier, "op", t - timedelta(days=8), weight=150.0),  # all before t − 7 d
    ])
    slos = [_moment_slo(later, 7), _moment_slo(earlier, 7)]
    for slo in slos:
        await storage.save_slo(slo)

    for slo in slos:
        at = await budget_at(get_tenant_id(), slo, t, now=now)
        assert (at.has_data, at.budget_remaining, at.sli, at.total, at.bad, at.allowed_bad) == (
            False, None, None, 0.0, 0.0, 0.0,
        )


async def test_a_moment_whose_minutes_are_gone_has_no_figure(measured_on, late_store_clock):
    """10 days back the store reads whole hours: at minute 37 there is no figure that stops at the moment.
    At that hour's start the window is whole hours, and the figure is sli_window's over it."""
    now, service = late_store_clock, f"svc-{uuid.uuid4().hex[:8]}"
    hour = floor_to(now - timedelta(days=10), HOUR)
    await measured_on.write_spans(get_tenant_id(), [
        _span(service, "op", hour - timedelta(days=2), weight=1_000.0),
        _span(service, "op", hour - 2 * HOUR, error=True, weight=10.0),
        _span(service, "op", hour + 10 * MINUTE, error=True, weight=40.0),
        _span(service, "op", hour + 50 * MINUTE, weight=500.0),
    ])
    slo = _moment_slo(service, 30)
    await storage.save_slo(slo)

    assert await budget_at(get_tenant_id(), slo, hour + 37 * MINUTE, now=now) is None
    at = await budget_at(get_tenant_id(), slo, hour, now=now)
    key = OperationKey(service, "op")
    counts = sli_counts(slo, (await reads_sli_window(get_tenant_id(), [key], hour - timedelta(days=30), hour, now=now))[key])

    assert (at.total, at.bad, at.has_data) == (counts.total, counts.bad, True) == (1_010.0, 10.0, True)


async def test_a_correction_added_after_the_moment_counts_only_when_asked(measured_on, late_store_clock):
    """A correction added after t over 60 failures: removed from the budget at t as it reads now, kept as it
    stood at t. One added before t is removed both ways."""
    now, service = late_store_clock, f"svc-{uuid.uuid4().hex[:8]}"
    t = floor_to(now, HOUR) - 2 * HOUR + 37 * MINUTE
    await measured_on.write_spans(get_tenant_id(), [
        _span(service, "op", t - timedelta(days=2), weight=1_000.0),
        _span(service, "op", t - timedelta(days=1), error=True, weight=15.0),
        _span(service, "op", t - timedelta(hours=4, minutes=30), error=True, weight=60.0),
        _span(service, "op", t - timedelta(hours=2, minutes=15), error=True, weight=20.0),
    ])
    slo = _moment_slo(service, 7)
    await storage.save_slo(slo)
    await storage.create_correction_window(CorrectionWindow(
        id=str(uuid.uuid4()), slo_id=slo.id, start=t - 5 * HOUR, end=t - 4 * HOUR, reason="added after",
        created_at=t + HOUR,
    ))
    await storage.create_correction_window(CorrectionWindow(
        id=str(uuid.uuid4()), slo_id=slo.id, start=t - timedelta(hours=2, minutes=30), end=t - 2 * HOUR,
        reason="added before", created_at=t - HOUR,
    ))

    as_now = await budget_at(get_tenant_id(), slo, t, now=now)
    as_then = await budget_at(get_tenant_id(), slo, t, now=now, corrections_as_of=t)

    assert (as_now.total, as_now.bad, as_now.corrections_removed) == (1_015.0, 15.0, 2)
    assert (as_then.total, as_then.bad, as_then.corrections_removed) == (1_075.0, 75.0, 1)


async def test_a_budget_at_a_moment_stays_in_its_tenant(measured_on, late_store_clock, monkeypatch):
    now, service = late_store_clock, f"svc-{uuid.uuid4().hex[:8]}"
    t = floor_to(now, HOUR) - 2 * HOUR + 37 * MINUTE
    other = _tenant()
    await measured_on.write_spans(get_tenant_id(), [_span(service, "op", t - timedelta(days=2), weight=1_000.0)])
    await measured_on.write_spans(other, [
        _span(service, "op", t - HOUR, error=True, weight=5_000.0),  # in the window's whole hours
        _span(service, "op", floor_to(t, HOUR) + 10 * MINUTE, error=True, weight=5_000.0),  # in its minutes
    ])
    slo = _moment_slo(service, 7)
    await storage.save_slo(slo)

    at = await budget_at(get_tenant_id(), slo, t, now=now)
    assert (at.total, at.bad) == (1_000.0, 0.0)

    reads: list[str] = []
    for name in ("sli_window", "sli_series", "sli_inside", "sli_first_request", "sli_window_start"):
        monkeypatch.setattr(measured_on, name, lambda *a, _name=name, **k: reads.append(_name))
    with pytest.raises(ValueError):
        await budget_at(other, slo, t, now=now)
    assert reads == []


async def test_the_error_budget_agents_hourly_history_is_the_budget_at_each_hour(measured_on, late_store_clock):
    """Every finished hour of the Error Budget agent's history is the budget at that hour's end, and the
    running hour's is the budget at now, a correction over one hour's failures removed from both."""
    now, service = late_store_clock, f"svc-{uuid.uuid4().hex[:8]}"
    spans = [_span(service, "op", now - timedelta(days=3), weight=500.0)]
    spans += [_span(service, "op", floor_to(now, HOUR) - h * HOUR + 5 * MINUTE, weight=100.0) for h in range(30)]
    spans += [_span(service, "op", floor_to(now, HOUR) - h * HOUR + 20 * MINUTE, error=True, weight=3.0) for h in (1, 3, 7, 12)]
    await measured_on.write_spans(get_tenant_id(), spans)
    slo = _moment_slo(service, 30)
    await storage.save_slo(slo)
    corrected = floor_to(now, HOUR) - 7 * HOUR + 20 * MINUTE
    await storage.create_correction_window(CorrectionWindow(
        id=str(uuid.uuid4()), slo_id=slo.id, start=corrected, end=corrected + MINUTE, reason="planned",
    ))

    points = (await budget_series(get_tenant_id(), [slo], now))[slo.id]

    assert len(points) == 24
    for point in points:
        end = datetime.fromisoformat(str(point["timestamp"])) + HOUR
        at = await budget_at(get_tenant_id(), slo, min(end, now), now=now)
        assert point["budget_remaining"] == at.budget_remaining, point["timestamp"]


async def test_the_peak_hour_leaves_out_hours_with_too_few_bad_requests(measured_on, late_store_clock):
    """A burn of 300 from 3 bad requests couldn't fire a burn row: the peak is the hour burning at 10."""
    now, service = late_store_clock, f"svc-{uuid.uuid4().hex[:8]}"
    start = floor_to(now, HOUR) - 7 * HOUR
    minute = start + 90 * MINUTE
    quiet_hour = floor_to(minute + 3 * HOUR, HOUR)
    await measured_on.write_spans(get_tenant_id(), [
        _span(service, "op", minute + 30 * timedelta(seconds=1), weight=990.0),
        _span(service, "op", minute + 30 * timedelta(seconds=1), error=True, weight=10.0),
        _span(service, "op", quiet_hour + 20 * MINUTE, weight=7.0),
        _span(service, "op", quiet_hour + 20 * MINUTE, error=True, weight=3.0),
    ])
    slo = _moment_slo(service, 30)

    peak = await peak_burn(get_tenant_id(), slo, start, start + 6 * HOUR, now=now)

    assert (peak.burn_rate, peak.at, peak.total, peak.bad) == (10.0, minute + MINUTE, 1_000.0, 10.0)


async def test_no_peak_when_no_hour_has_enough_bad_requests(measured_on, late_store_clock):
    now, service = late_store_clock, f"svc-{uuid.uuid4().hex[:8]}"
    start = floor_to(now, HOUR) - 7 * HOUR
    await measured_on.write_spans(get_tenant_id(), [
        _span(service, "op", start + 30 * MINUTE, weight=200.0),
        _span(service, "op", start + 40 * MINUTE, error=True, weight=4.0),
        _span(service, "op", start + 3 * HOUR, error=True, weight=4.0),
        _span(service, "op", start + 3 * HOUR, weight=200.0),
    ])
    slo = _moment_slo(service, 30)

    assert await peak_burn(get_tenant_id(), slo, start, start + 6 * HOUR, now=now) is None
    assert await peak_burn(get_tenant_id(), _moment_slo(f"svc-{uuid.uuid4().hex[:8]}"), start, start + 6 * HOUR, now=now) is None


async def test_the_peak_is_a_rolling_hour_and_keeps_out_corrections(measured_on, late_store_clock):
    """6 failures at minute 50 and 6 at minute 10 of the next hour: no clock hour holds 12, a rolling one
    does. A correction over the second 6 moves the peak to the earliest hour holding the first 6."""
    now, service = late_store_clock, f"svc-{uuid.uuid4().hex[:8]}"
    hour = floor_to(now, HOUR) - 4 * HOUR
    await measured_on.write_spans(get_tenant_id(), [
        _span(service, "op", hour + 30 * MINUTE, weight=500.0),
        _span(service, "op", hour + 50 * MINUTE, error=True, weight=6.0),
        _span(service, "op", hour + HOUR + 10 * MINUTE, error=True, weight=6.0),
        _span(service, "op", hour + HOUR + 30 * MINUTE, weight=500.0),
    ])
    slo = _moment_slo(service, 30)
    await storage.save_slo(slo)

    peak = await peak_burn(get_tenant_id(), slo, hour - HOUR, hour + 3 * HOUR, now=now)

    assert (peak.at, peak.total, peak.bad) == (hour + HOUR + 11 * MINUTE, 512.0, 12.0)
    assert peak.at != floor_to(peak.at, HOUR)

    await storage.create_correction_window(CorrectionWindow(
        id=str(uuid.uuid4()), slo_id=slo.id, start=hour + HOUR + 10 * MINUTE, end=hour + HOUR + 11 * MINUTE, reason="planned",
    ))
    corrected = await peak_burn(get_tenant_id(), slo, hour - HOUR, hour + 3 * HOUR, now=now)

    assert (corrected.at, corrected.total, corrected.bad) == (hour + 51 * MINUTE, 506.0, 6.0)


async def test_a_tenant_with_no_spans_has_no_history(store):
    tenant, other = _tenant(), _tenant()
    await store.write_spans(other, [_span("svc", "op", _base())])
    assert await store.history_start(tenant) is None


async def test_history_starts_at_the_tenants_oldest_span(store):
    tenant, other = _tenant(), _tenant()
    now = datetime.now(timezone.utc)
    oldest = now - timedelta(days=2)
    await store.write_spans(tenant, [_span("svc", "op", now - timedelta(hours=1)), _span("db", "q", oldest)])
    await store.write_spans(other, [_span("svc", "op", now - timedelta(days=3))])

    start = await store.history_start(tenant)

    assert start.utcoffset() == timedelta(0)
    assert floor_to(oldest, HOUR) <= start <= oldest  # a store reading hourly rollups answers to the hour


async def test_history_does_not_start_before_retention(store):
    tenant = _tenant()
    now = datetime.now(timezone.utc)
    fresh = now - timedelta(hours=1)
    await store.write_spans(tenant, [_span("svc", "op", now - timedelta(days=8)), _span("svc", "op", fresh)])
    await store.apply_retention(RetentionSettings(
        raw_days=7, log_days=30, minute_rollup_days=7, hourly_rollup_days=7,
    ))

    start = await store.history_start(tenant)

    assert floor_to(fresh, HOUR) <= start <= fresh


# --- a pinned read: one of a chart's buckets, read again as the chart read it ------------------------

SEVEN_DAYS = RetentionSettings(raw_days=7, log_days=30, minute_rollup_days=7, hourly_rollup_days=7)
LATER = 30 * MINUTE  # how long after its chart a bucket is read again


async def _kept_7_days(store):
    """The store keeping 7 days of everything: memory and ClickHouse after a retention pass, Postgres built
    with ``retention_days=7`` as production builds it, which cuts its reads at the horizon with nothing
    deleted yet."""
    if isinstance(store, PostgresTelemetryStore):
        return PostgresTelemetryStore(store._storage, build_index=False, retention_days=7)
    await store.apply_retention(SEVEN_DAYS)
    return store


def _counted(bucket: SliBucket) -> tuple:
    """What a bucket counted, and by which rule."""
    return (
        bucket.start, bucket.total, bucket.errors, bucket.uncounted, bucket.sli_set, bucket.entry_lookback_days,
        bucket.latency,
    )


def _added_up(buckets: list[SliBucket]) -> tuple[tuple[float, float, float], dict[int, float]]:
    """Some buckets' total, errors and weight left uncounted, and their histogram, added up."""
    counts = (sum(b.total for b in buckets), sum(b.errors for b in buckets), sum(b.uncounted for b in buckets))
    return counts, histogram.merge(b.latency or {} for b in buckets)


@pytest.mark.parametrize("all_spans", [False, True], ids=["sli", "all spans"])
@pytest.mark.parametrize("days, step", [(7, HOUR), (30, 6 * HOUR), (90, timedelta(days=1))], ids=["7-day chart", "30-day chart", "90-day chart"])
async def test_a_pinned_read_reproduces_the_charts_buckets(store, store_clock, late_store_clock, days, step, all_spans):
    """A chart's bucket read again half an hour later, alone, with the chart's now and resolution, counts
    what its bar did, on a store keeping 7 days: the first, the one the horizon cuts through, one in the
    middle and the one still filling. By its own start the 7-day chart's first bucket plans whole hours,
    from the next one after the horizon: nothing, where the chart counted its minutes from the horizon on.
    For an operation and its whole service, as an SLO's charts read them and as the service page's do,
    every span counted (all_spans)."""
    tenant, now = _tenant(), late_store_clock
    edge = now - timedelta(days=7)
    middle = floor_to(now - timedelta(days=3), step)
    server = _span("svc", "op", now - 2 * HOUR, kind="SERVER")
    await store.write_spans(tenant, [
        server,
        _span("svc", "op", edge - 2 * MINUTE, error=True, weight=100.0),  # before the horizon
        _span("svc", "op", edge + 2 * MINUTE, 500.0, error=True, weight=3.0, kind="SERVER"),
        _span("svc", "op", edge + 2 * MINUTE, weight=1000.0, kind="CLIENT", parent=server.span_id),  # a call out
        _span("svc", "op", middle + 10 * MINUTE, 20.0, weight=5.0, kind="SERVER"),
        _span("svc", "op", middle + step - MINUTE, 2000.0, error=True, weight=7.0, kind="SERVER"),
        _span("svc", "refund", middle + 20 * MINUTE, 40.0, error=True, weight=13.0, kind="SERVER"),
        _span("svc", "op", now - MINUTE, 50.0, weight=11.0, kind="SERVER"),
    ])
    store = await _kept_7_days(store)
    charts = {
        key: (await store.sli_series(
            tenant, [key], now - timedelta(days=days), now, step, with_latency=True, all_spans=all_spans, now=now,
        ))[key]
        for key in (OperationKey("svc", "op"), OperationKey("svc", None))
    }

    store_clock.run_from(now + LATER)
    for key, chart in charts.items():
        cut = next(b for b in chart.buckets if b.start <= edge < b.start + chart.step)
        for bucket in (chart.buckets[0], cut, next(b for b in chart.buckets if b.start == middle), chart.buckets[-1]):
            at = f"{key} at {bucket.start}"
            [again] = (await store.sli_series(
                tenant, [key], bucket.start, min(bucket.start + chart.step, now), chart.step, with_latency=True,
                all_spans=all_spans, resolution=chart.resolution, now=now,
            ))[key].buckets
            assert _counted(again) == _counted(bucket), at
            [split] = (await store.sli_breakdown(
                tenant, key, bucket.start, min(bucket.start + chart.step, now), chart.step,
                resolution=chart.resolution, rank=SliRank(by="errors"), all_spans=all_spans, now=now,
            )).series.buckets
            assert _counted(split) == _counted(bucket), f"{at}, split by operation"
        pinned = await store.sli_series(
            tenant, [key], now - timedelta(days=days), now, step, with_latency=True, all_spans=all_spans,
            resolution=chart.resolution, now=now,
        )
        assert pinned[key] == chart, key  # pinned to what it planned, the chart reads as it did
        dragged = await store.sli_breakdown(
            tenant, key, chart.buckets[0].start, now, step, resolution=chart.resolution, rank=SliRank(by="total"),
            all_spans=all_spans, now=now,
        )
        assert [_counted(b) for b in dragged.series.buckets] == [_counted(b) for b in chart.buckets], key

        # The minutes the horizon left in the 7-day chart's first bucket count, the call out among them when
        # every span does; the 30- and 90-day charts' hours start after it.
        out = 1000.0 if all_spans else 0.0
        assert (cut.total, cut.errors) == ((3.0 + out, 3.0) if days == 7 else (0.0, 0.0)), key
        refund = 13.0 if key.operation_name is None else 0.0
        assert sum(b.total for b in chart.buckets) == cut.total + 1.0 + 5.0 + 7.0 + 11.0 + refund, key
        if days == 7:
            first = chart.buckets[0]
            assert (chart.resolution, first) == (MINUTE, cut)
            assert plan_series(first.start, first.start + chart.step, chart.step, now=now).resolution == HOUR
        else:
            assert chart.resolution == HOUR


@pytest.mark.parametrize("days, step", [
    (1, 15 * MINUTE), (7, HOUR), (30, 6 * HOUR), (90, timedelta(days=1)),
], ids=["24-hour chart", "7-day chart", "30-day chart", "90-day chart"])
async def test_a_series_counted_from_its_ranges_start_adds_up_to_the_window(store, store_clock, days, step):
    """Read at 13:38, each chart's range starts inside its first bucket. Asked to count from there
    (from_range_start), the first bucket keeps its start and leaves out what came before the range, to the
    resolution, and the series adds up to sli_window over the same range; so does a breakdown of it. Not
    asked, the first bucket is a whole one, as ever."""
    now = floor_to(datetime.now(timezone.utc), timedelta(days=1)) - 10 * HOUR - 22 * MINUTE + timedelta(seconds=30)
    store_clock.run_from(now + LATE)
    tenant, start, resolution = _tenant(), now - timedelta(days=days), MINUTE if days <= 7 else HOUR
    first, counted = floor_to(start, step), floor_to(start, resolution)
    assert first < counted
    await store.write_spans(tenant, [
        _span("svc", "op", first + timedelta(seconds=1), error=True, weight=100.0, kind="SERVER"),
        _span("svc", "op", counted - timedelta(seconds=1), 20.0, weight=1000.0, kind="SERVER"),
        _span("svc", "op", counted + timedelta(seconds=1), 500.0, error=True, weight=3.0, kind="SERVER"),
        _span("svc", "refund", counted + timedelta(seconds=2), 40.0, weight=5.0, kind="SERVER"),
        _span("svc", "op", now - timedelta(days=days) / 2, 60.0, weight=7.0, kind="SERVER"),
        _span("svc", "op", now - MINUTE, 900.0, error=True, weight=11.0, kind="SERVER"),
    ])

    for key, refunds in ((OperationKey("svc", "op"), 0.0), (OperationKey("svc", None), 5.0)):
        window = (await store.sli_window(tenant, [key], start, now, with_latency=True, now=now))[key]
        whole = (await store.sli_series(tenant, [key], start, now, step, with_latency=True, now=now))[key]
        series = (await store.sli_series(
            tenant, [key], start, now, step, with_latency=True, from_range_start=True, now=now,
        ))[key]
        split = await store.sli_breakdown(
            tenant, key, start, now, step, resolution=resolution, rank=SliRank(by="errors"), from_range_start=True, now=now,
        )

        assert window.start == counted
        assert (window.total, window.errors) == (21.0 + refunds, 14.0)
        assert _added_up(series.buckets) == _added_up([window]), key
        assert (series.step, series.resolution) == (whole.step, whole.resolution) == (step, resolution)
        assert [b.start for b in series.buckets] == [b.start for b in whole.buckets]
        assert series.buckets[0].start == first
        assert (series.buckets[0].total, series.buckets[0].errors) == (3.0 + refunds, 3.0)
        assert (whole.buckets[0].total, whole.buckets[0].errors) == (1103.0 + refunds, 103.0)
        assert [_counted(b) for b in series.buckets[1:]] == [_counted(b) for b in whole.buckets[1:]]
        assert [_counted(b) for b in split.series.buckets] == [_counted(b) for b in series.buckets], key
        assert _added_up([b for row in split.operations for b in row.buckets]) == _added_up(series.buckets), key


@pytest.mark.parametrize("bad", ["availability", "latency"])
async def test_a_list_over_an_hourly_bar_the_horizon_cuts_through_weighs_what_the_bar_counted(store, store_clock, bad):
    """The 30-day chart's 6-hour bucket the 7-day horizon cuts through, on a store keeping 7 days. Its bar counts
    whole hours from the first the store holds as of the chart. The request list over it starts there too, not
    at the horizon's next minute, so what it counts weighs the bar's bad count, By status adds up to the bar, and
    nothing the bar counted is expired. The chart is read 80 minutes into a 6-hour bucket, so the horizon falls
    in the bucket's second hour, with 40 minutes of spans after it that the bar leaves out."""
    now = floor_to(datetime.now(timezone.utc), 6 * HOUR) + 6 * HOUR + 80 * MINUTE + timedelta(seconds=15)
    store_clock.run_from(now + LATE)
    tenant, edge, key = _tenant(), now - timedelta(days=7), OperationKey("svc", "pay")
    bucket_start = floor_to(edge, 6 * HOUR)
    await store.write_spans(tenant, [
        _span("svc", "pay", when + timedelta(seconds=i), ms, error=error, kind="SERVER")
        for when, ms, error, many in (
            (edge - 2 * MINUTE, 400.0, True, 100),  # before the horizon
            (edge + 20 * MINUTE, 400.0, True, 3),  # after it, before the hour
            (bucket_start + 2 * HOUR + 30 * MINUTE, 20.0, True, 5),
            (bucket_start + 3 * HOUR, 400.0, False, 7),
            (bucket_start + 4 * HOUR, 20.0, False, 11),
        )
        for i in range(many)
    ])
    store = await _kept_7_days(store)
    chart = (await store.sli_series(tenant, [key], now - timedelta(days=30), now, 6 * HOUR, with_latency=True, now=now))[key]
    [cut] = [b for b in chart.buckets if b.start == bucket_start]
    slo = SloDefinition(
        id=str(uuid.uuid4()), name="n", service_name="svc", operation_name="pay", slo_type=SloType(bad),
        target=0.95 if bad == "availability" else 300.0,
    )
    rule, counted = bad_spans(slo), sli_counts(slo, cut).bad

    pin = Pin(start=cut.start, end=cut.start + chart.step, step=chart.step, resolution=chart.resolution, as_of=now)
    asked = now + 2 * MINUTE  # the click, on the held clock
    traces = held_traces(
        pin, await store.span_retention_horizon(now=asked), counted_from=await store.sli_held_from(pin.resolution, now=now),
    )
    start, end = raw_window(pin, traces)
    query = SpanQuery(
        service_name="svc", operation_name="pay", entry_only=cut.sli_set == SliSet.SERVED, start=start, end=end,
        errors_only=rule.errors_only, over_bucket=rule.over_bucket, weighted_only=True, limit=100,
    )
    count = await store.count_spans(tenant, query, by=SpanGroupBy.STATUS, now=asked)

    assert chart.resolution == HOUR and counted == (5.0 if bad == "availability" else 7.0)
    assert (start, end) == (bucket_start + 2 * HOUR, pin.end)
    assert (count.spans, count.weight) == (counted, pytest.approx(counted))
    assert sum(g.weight for g in count.groups) == pytest.approx(counted)
    assert not traces.expired and not traces.partly_expired
    stored = StoredSpans(spans=count.spans, weight=count.weight, capped=count.capped)
    assert limited_by(traces, stored, counted, past_as_of=pin.in_progress) == []


@pytest.mark.parametrize(("step", "resolution"), [(15 * MINUTE, MINUTE), (HOUR, HOUR)], ids=["in minutes", "in hours"])
async def test_a_live_buckets_list_holds_no_span_that_ended_after_the_chart(store, step, resolution):
    """A chart's last bucket, still filling at its as_of. Its list reads up to as_of, not to the end of as_of's
    minute or hour: a span that ended after the chart was drawn, stored by the time of the click two minutes
    later, is neither counted nor listed, failed or slow, newest or slowest first, nor in By status. Nor is it
    in the breakdown's count of the cell holding as_of, every request of it, which its rollups can't say. A
    count of what the cell holds past as_of, which a count of the whole cell that can't finish takes off its
    rollups, holds those after it in the cell and nothing before."""
    as_of = floor_to(datetime.now(timezone.utc), HOUR) - HOUR + 37 * MINUTE + timedelta(seconds=29.5)
    asked = as_of + 2 * MINUTE
    tenant, start = _tenant(), floor_to(as_of, step)
    drawn = [
        _span("svc", "pay", as_of - timedelta(seconds=5 + 7 * i), 400.0 + i, error=i % 2 == 0, kind="SERVER")
        for i in range(8)
    ] + [_span("svc", "pay", as_of - timedelta(milliseconds=1), 650.0, error=True, kind="SERVER")]
    after = [  # in as_of's own minute, and later in its hour
        _span("svc", "pay", as_of + timedelta(milliseconds=1), 900.0, error=True, kind="SERVER"),
        _span("svc", "pay", as_of + timedelta(seconds=20), 30.0, error=True, kind="SERVER"),
        _span("svc", "pay", as_of + 20 * MINUTE, 1200.0, error=True, kind="SERVER"),
    ]
    await store.write_spans(tenant, [*drawn, *after])
    pin = Pin(start=start, end=as_of, step=step, resolution=resolution, as_of=as_of)
    traces = held_traces(
        pin, await store.span_retention_horizon(now=asked), counted_from=await store.sli_held_from(resolution, now=as_of),
    )
    window = raw_window(pin, traces)
    assert pin.in_progress and window == (start, as_of)

    slow = histogram.bucket_index(300.0)
    for errors_only, over_bucket, order in (
        (True, None, SpanOrder.NEWEST), (True, None, SpanOrder.SLOWEST), (False, slow, SpanOrder.SLOWEST),
        (False, slow, SpanOrder.NEWEST),
    ):
        query = SpanQuery(
            service_name="svc", operation_name="pay", entry_only=True, start=window[0], end=window[1],
            errors_only=errors_only, over_bucket=over_bucket, weighted_only=True, order=order, limit=100,
        )
        expected = sorted(
            span.span_id for span in drawn
            if (span.is_error if errors_only else histogram.bucket_index(span.duration_ms) > slow)
        )
        count = await store.count_spans(tenant, query, by=SpanGroupBy.STATUS, now=asked)
        found = await store.find_spans(tenant, query, now=asked)

        assert sorted(span.span_id for span in found) == expected, (errors_only, order)
        assert (count.spans, count.weight) == (len(expected), pytest.approx(len(expected)))
        assert sum(group.spans for group in count.groups) == len(expected)

    cell = open_cell(pin, resolution)
    every = SpanQuery(
        service_name="svc", operation_name="pay", entry_only=True, start=cell[0], end=cell[1], weighted_only=True,
    )
    in_cell = [span for span in drawn if span.end_time >= cell[0]]
    count = await store.count_spans(tenant, every, now=asked)
    assert cell == (floor_to(as_of, resolution), as_of) and len(in_cell) == (5 if resolution == MINUTE else 9)
    assert (count.spans, count.weight) == (len(in_cell), pytest.approx(len(in_cell)))

    tail = open_tail(pin, resolution)
    late = await store.count_spans(tenant, every.model_copy(update={"start": tail[0], "end": tail[1]}), now=asked)
    in_tail = [span for span in after if span.end_time < tail[1]]
    assert tail == (as_of, cell[0] + resolution) and len(in_tail) == (2 if resolution == MINUTE else 3)
    assert (late.spans, late.weight) == (len(in_tail), pytest.approx(len(in_tail)))


async def test_a_read_at_a_resolution_no_store_keeps_is_refused(store):
    now, key = datetime.now(timezone.utc), OperationKey("svc", "op")
    with pytest.raises(ValueError):
        await store.sli_series(_tenant(), [key], now - HOUR, now, HOUR, resolution=5 * MINUTE, now=now)
    with pytest.raises(ValueError):
        await store.sli_held_from(timedelta(days=1), now=now)


@pytest.mark.parametrize("age", [timedelta(hours=4), timedelta(days=10)], ids=["inside 7 days", "past 7 days"])
async def test_minutes_and_hours_count_the_same_spans_over_whole_hours(store, age):
    """Over whole hours a read in minutes counts what a read in hours does: total, errors, what it left
    uncounted and the histogram, hour by hour and over its 15-minute steps added up, for an operation and a
    whole service. A span counts when floor(t, 1 min) is in [a, b), and that holds exactly when floor(t, 1 h)
    is, for a and b on the hour, so an hourly chart's bucket can be shown in minutes."""
    tenant, now = _tenant(), datetime.now(timezone.utc)
    start = floor_to(now - age, HOUR)
    end = start + 3 * HOUR
    server = _span("svc", "a", start + 5 * MINUTE, kind="SERVER")
    await store.write_spans(tenant, [
        server,
        _span("svc", "a", start - timedelta(milliseconds=1), weight=64.0),  # the hour before
        _span("svc", "a", start, 12.0, weight=0.5),
        _span("svc", "a", start + HOUR - timedelta(milliseconds=1), 300.0, error=True, weight=2.5),
        _span("svc", "a", start + HOUR, 3000.0, weight=1.25, kind="SERVER"),
        _span("svc", "b", start + 90 * MINUTE + timedelta(seconds=30), 45.0, error=True, weight=4.0, kind="SERVER"),
        _span("svc", "a", start + 2 * HOUR, weight=1000.0, kind="CLIENT", parent=server.span_id),  # a call out
        _span("svc", "a", end - timedelta(seconds=1), 700.0, weight=8.0),
        _span("svc", "a", end, weight=128.0),  # the hour after
    ])
    keys = [OperationKey("svc", "a"), OperationKey("svc", "b"), OperationKey("svc", None)]

    async def read(step: timedelta, resolution: timedelta) -> dict[OperationKey, SliSeries]:
        return await store.sli_series(tenant, keys, start, end, step, with_latency=True, resolution=resolution, now=now)

    minutes, hours, quarters = await read(HOUR, MINUTE), await read(HOUR, HOUR), await read(15 * MINUTE, MINUTE)

    for key in keys:
        assert (minutes[key].resolution, hours[key].resolution, quarters[key].resolution) == (MINUTE, HOUR, MINUTE)
        assert [b.start for b in minutes[key].buckets] == [b.start for b in hours[key].buckets] == [
            start, start + HOUR, start + 2 * HOUR,
        ]
        for i, hour in enumerate(hours[key].buckets):
            (counts, latency) = _added_up([hour])
            for read_in_minutes in ([minutes[key].buckets[i]], quarters[key].buckets[4 * i:4 * i + 4]):
                (minute_counts, minute_latency) = _added_up(read_in_minutes)
                assert minute_counts == pytest.approx(counts), f"{key} at {hour.start}"
                assert minute_latency == pytest.approx(latency), f"{key} at {hour.start}"
    whole = _added_up(hours[OperationKey("svc", None)].buckets)
    assert whole[0] == pytest.approx((0.5 + 2.5 + 1.25 + 4.0 + 8.0 + 1.0, 2.5 + 4.0, 1000.0))


async def test_sli_held_from_is_where_whole_buckets_begin(store, late_store_clock):
    """On a store keeping 7 days, where a series at each resolution starts counting, as of the caller's now:
    it reads every bucket from there on, and none before it, whatever the bucket still holds. It's the
    first whole bucket after the SLI horizon. Before any retention a store holding everything says None
    (ClickHouse's rollups are always kept for a set time: by default minutes 90 days, hours 395)."""
    tenant, now = _tenant(), late_store_clock
    edge, key = now - timedelta(days=7), OperationKey("svc", "op")
    await store.write_spans(tenant, [
        _span("svc", "op", floor_to(edge, MINUTE) + timedelta(minutes=m, seconds=30)) for m in range(-180, 180)
    ])
    before = [await store.sli_held_from(resolution, now=now) for resolution in (MINUTE, HOUR)]
    store = await _kept_7_days(store)
    horizon = await store.sli_retention_horizon(now=now)

    if store.name == "clickhouse":
        assert before == [ceil_to(now - timedelta(days=90), MINUTE), ceil_to(now - timedelta(days=395), HOUR)]
    else:
        assert before == [None, None]
    assert await store.sli_held_from(HOUR, now=now) == ceil_to(horizon, HOUR)
    for resolution, buckets in ((MINUTE, 5), (HOUR, 2)):
        held = await store.sli_held_from(resolution, now=now)
        assert ceil_to(edge, resolution) <= held <= ceil_to(edge + LATE, resolution) and held == floor_to(held, resolution)
        series = (await store.sli_series(
            tenant, [key], held - buckets * resolution, held + buckets * resolution, resolution,
            resolution=resolution, now=now,
        ))[key]
        assert [b.total for b in series.buckets] == [0.0] * buckets + [resolution / MINUTE] * buckets, resolution


@pytest.mark.parametrize("resolution", [MINUTE, HOUR], ids=["in minutes", "in hours"])
async def test_no_sli_read_counts_spans_from_before_the_store_began(store, monkeypatch, resolution):
    """A store that began at 14:23 today, sent spans that ended before: each SLI read starts at the minute, or the
    hour, it began in, as sli_window does, and says so (sli_held_from). Spans before that are in no bucket of a
    series or a breakdown and are no key's last. A correction is read by retention alone, since a read in hours
    counts the whole hour the store began in: each caller starts it where its own read starts counting. Postgres
    keeps no start of its own: there every read counts them, alike."""
    tenant, now = _tenant(), datetime.now(timezone.utc)
    began = floor_to(now, timedelta(days=1)) - timedelta(days=3) + 14 * HOUR + 23 * MINUTE + timedelta(seconds=10)
    has_start = hasattr(store, "_started_at")
    if has_start:
        monkeypatch.setattr(store, "_started_at", began)
    first = floor_to(began, resolution)
    start, end = first - 6 * HOUR, floor_to(began, HOUR) + 6 * HOUR
    op, whole, gone = OperationKey("svc", "op"), OperationKey("svc", None), OperationKey("svc", "gone")
    await store.write_spans(tenant, [
        _span("svc", "op", first - timedelta(seconds=1), error=True, weight=100.0, kind="SERVER"),
        _span("svc", "gone", first - 2 * HOUR, weight=1000.0, kind="SERVER"),
        _span("svc", "op", first + timedelta(seconds=1), error=True, weight=2.0, kind="SERVER"),
        _span("svc", "op", began + HOUR, weight=5.0, kind="SERVER"),
    ])
    # Where the store has no start of its own.
    kept = {op: (100.0, 100.0), whole: (1100.0, 100.0), gone: (1000.0, 0.0)}
    before = {op: (0.0, 0.0), whole: (0.0, 0.0), gone: (0.0, 0.0)} if has_start else kept
    since = {op: (7.0, 2.0), whole: (7.0, 2.0), gone: (0.0, 0.0)}
    expected = {key: tuple(a + b for a, b in zip(before[key], since[key])) for key in since}

    def counted(buckets: list[SliBucket]) -> tuple[float, float]:
        return sum(b.total for b in buckets), sum(b.errors for b in buckets)

    series = await store.sli_series(tenant, list(since), start, end, HOUR, resolution=resolution, now=now)
    inside = await store.sli_inside(tenant, list(since), floor_to(start, HOUR), end, now=now)
    last = await store.sli_last_bucket(tenant, [op, gone], now - timedelta(days=6), now, HOUR, now=now)

    assert {key: counted(series[key].buckets) for key in since} == expected
    for key in since:
        split = await store.sli_breakdown(
            tenant, key, start, end, HOUR, resolution=resolution, rank=SliRank(by="errors"), now=now,
        )
        assert counted(split.series.buckets) == expected[key], key
        assert counted([b for row in split.operations for b in row.buckets]) == expected[key], key
    assert {key: counted(inside[key]) for key in since} == {
        key: tuple(a + b for a, b in zip(kept[key], since[key])) for key in since
    }
    assert last[op] == floor_to(began + HOUR, HOUR)
    assert (last[gone] is None) == has_start
    assert await store.sli_held_from(resolution, now=now) == (first if has_start else None)


async def test_span_retention_horizon_is_where_spans_start(store):
    """Raw spans start where raw retention cuts, as of the caller's now: none from before it is found, one
    3 minutes after it is. Before any retention a store deleting nothing says None (ClickHouse's spans are
    always kept for a set time, RetentionSettings().raw_days by default)."""
    tenant, now = _tenant(), datetime.now(timezone.utc)
    edge = now - timedelta(days=7)
    old, kept = _span("svc", "op", edge - 3 * MINUTE), _span("svc", "op", edge + 3 * MINUTE)
    await store.write_spans(tenant, [old, kept])
    before = await store.span_retention_horizon(now=now)
    await store.apply_retention(SEVEN_DAYS)

    horizon = await store.span_retention_horizon(now=now)
    found = await store.find_spans(tenant, SpanQuery(service_name="svc", start=edge - 10 * MINUTE, end=edge + 10 * MINUTE))
    counted = await store.count_spans(
        tenant, SpanQuery(service_name="svc", start=edge - 10 * MINUTE, end=edge + 10 * MINUTE), now=now,
    )
    before_it = await store.count_spans(
        tenant, SpanQuery(service_name="svc", start=edge - 10 * MINUTE, end=edge - MINUTE), by=SpanGroupBy.STATUS, now=now,
    )

    assert before == (now - timedelta(days=RetentionSettings().raw_days) if store.name == "clickhouse" else None)
    if store.name == "memory":  # where its retention pass cut, a moment after the test's now
        assert edge < horizon < edge + timedelta(seconds=5)
    else:
        assert horizon == edge
    assert [span.span_id for span in found] == [kept.span_id]
    assert (counted.spans, counted.weight) == (1, 1.0)
    assert before_it == SpanCount(spans=0, weight=0.0, heaviest=0.0, capped=False, groups=[])


# --- sli_breakdown: one key's cells by operation ------------------------------------------------------

SLOW_OVER = histogram.bucket_index(300.0)  # a 300 ms latency SLO's bucket: slower than it is slow
RANKS = [SliRank(by="errors"), SliRank(by="total"), SliRank(by="slow", over_bucket=SLOW_OVER)]


def _rows(breakdown: SliBreakdown) -> list[OperationSeries]:
    """A breakdown's operations, then its others."""
    return [*breakdown.operations, *([breakdown.others] if breakdown.others else [])]


def _assert_adds_up(breakdown: SliBreakdown) -> None:
    """Its operations, then its others, add up to its series bucket by bucket: exactly, in that order."""
    rows = _rows(breakdown)
    for i, bucket in enumerate(breakdown.series.buckets):
        parts = [row.buckets[i] for row in rows]
        assert all(part.start == bucket.start for part in parts)
        assert (bucket.total, bucket.errors, bucket.uncounted) == (
            sum(p.total for p in parts), sum(p.errors for p in parts), sum(p.uncounted for p in parts),
        ), bucket.start
        assert bucket.latency == histogram.merge(p.latency for p in parts), bucket.start


def _serving(base: datetime) -> list[SpanRecord]:
    """Three minutes of a service and a job, in weights whose sums are exact in any order. "pay" and "cart"
    serve, "sync" is an INTERNAL root (a scheduled run), "fetch" only calls out and "pay" has inner work; the
    job's spans are all INTERNAL children and calls out, so it has no deciding span."""
    server = _span("svc", "pay", base + timedelta(seconds=10), 100.0, kind="SERVER")
    return [
        server,
        _span("svc", "pay", base + timedelta(seconds=20), 400.0, error=True, weight=2.0, kind="SERVER"),
        _span("svc", "pay", base + MINUTE + timedelta(seconds=5), 20.0, weight=0.5, kind="SERVER"),
        _span("svc", "pay", base + 2 * MINUTE + timedelta(seconds=40), 10.0, weight=32.0, parent=server.span_id),
        _span("svc", "cart", base + MINUTE + timedelta(seconds=30), 1000.0, weight=4.0, kind="SERVER"),
        _span("svc", "cart", base + 2 * MINUTE + timedelta(seconds=1), 15.0, error=True, weight=0.25, kind="SERVER"),
        _span("svc", "sync", base + 2 * MINUTE + timedelta(seconds=10), 500.0, weight=1.5),
        _span("svc", "fetch", base + timedelta(seconds=15), 900.0, error=True, weight=8.0, kind="CLIENT", parent=server.span_id),
        _span("svc", "fetch", base + 2 * MINUTE + timedelta(seconds=50), 30.0, weight=16.0, kind="CLIENT", parent=server.span_id),
        _span("job", "nightly", base + timedelta(seconds=30), 50.0, weight=1.0, parent="run"),
        _span("job", "nightly", base + MINUTE + timedelta(seconds=30), 700.0, error=True, weight=0.5, parent="run"),
        _span("job", "upload", base + 2 * MINUTE + timedelta(seconds=30), 350.0, weight=2.0, kind="CLIENT", parent="run"),
    ]


@pytest.mark.parametrize("all_spans", [False, True], ids=["sli", "all spans"])
async def test_a_breakdown_adds_up_to_its_series(store, all_spans):
    """Operations, then others, add up to the breakdown's series bucket by bucket, exactly: total, errors,
    what the key's rule left uncounted, and the histogram. The series is what sli_series returns for the key
    over the same plan. For a served service, an operation that only calls out, an operation alone and a job,
    by each rank, naming one operation, two, or all of them."""
    tenant, base, now = _tenant(), _base(), datetime.now(timezone.utc)
    await store.write_spans(tenant, _serving(base))
    end = base + 3 * MINUTE
    operations = {"svc": 4, "job": 2}

    for key in (OperationKey("svc", None), OperationKey("svc", "pay"), OperationKey("svc", "fetch"), OperationKey("job", None)):
        expected = (await store.sli_series(
            tenant, [key], base, end, MINUTE, with_p50=True, with_latency=True, all_spans=all_spans,
            resolution=MINUTE, now=now,
        ))[key]
        held = operations[key.service_name] if key.operation_name is None else 1
        for rank in RANKS:
            for max_operations in (1, 2, MAX_BREAKDOWN_OPERATIONS):
                breakdown = await store.sli_breakdown(
                    tenant, key, base, end, MINUTE, resolution=MINUTE, rank=rank, max_operations=max_operations,
                    all_spans=all_spans, now=now,
                )
                at = (key, rank.by, max_operations)
                assert breakdown.series == expected, at
                _assert_adds_up(breakdown)
                # A row's percentiles come from what its buckets merge to, so a store works out none per bucket.
                assert all(b.latency is not None and (b.latency_p99_ms, b.latency_p50_ms) == (None, None)
                           for row in _rows(breakdown) for b in row.buckets), at
                assert len(breakdown.operations) == min(max_operations, held), at
                assert breakdown.other_operations == held - len(breakdown.operations), at
                assert (breakdown.others is None) == (breakdown.other_operations == 0), at
                assert all(len(row.buckets) == 3 for row in _rows(breakdown)), at

    whole = (await store.sli_series(tenant, [OperationKey("svc", None)], base, end, 3 * MINUTE, all_spans=all_spans, now=now))
    [bucket] = whole[OperationKey("svc", None)].buckets
    # Every span of the service when it reads all of them; else what it serves and its scheduled run.
    assert (bucket.total, bucket.errors, bucket.uncounted) == ((65.25, 10.25, 0.0) if all_spans else (9.25, 2.25, 56.0))


async def test_an_operation_is_counted_by_its_keys_rule(store):
    """In a served service an operation that only calls out shows no requests, its calls uncounted, as it adds
    nothing to the service's bar; read as its own key, with no deciding span, it counts every call."""
    tenant, base, now = _tenant(), _base(), datetime.now(timezone.utc)
    await store.write_spans(tenant, _serving(base))
    end, total = base + 3 * MINUTE, SliRank(by="total")

    service = await store.sli_breakdown(tenant, OperationKey("svc", None), base, end, 3 * MINUTE, resolution=MINUTE, rank=total, now=now)
    alone = await store.sli_breakdown(tenant, OperationKey("svc", "fetch"), base, end, 3 * MINUTE, resolution=MINUTE, rank=total, now=now)

    assert {row.operation: (row.buckets[0].total, row.buckets[0].errors, row.buckets[0].uncounted) for row in service.operations} == {
        "cart": (4.25, 0.25, 0.0), "pay": (3.5, 2.0, 32.0), "sync": (1.5, 0.0, 0.0), "fetch": (0.0, 0.0, 24.0),
    }
    assert [row.operation for row in service.operations] == ["cart", "pay", "sync", "fetch"]  # by requests counted
    assert {b.sli_set for row in service.operations for b in row.buckets} == {SliSet.SERVED}
    [row] = alone.operations
    assert (row.operation, row.buckets[0].total, row.buckets[0].errors, row.buckets[0].sli_set) == ("fetch", 24.0, 8.0, SliSet.ALL)


def _sixty_operations(base: datetime) -> list[SpanRecord]:
    """60 operations of one served service, ranked differently by errors, requests and slow requests, each
    spread over three minutes, and a heavy slow failing call out under op00. Every sixth has 300 ms and 304 ms
    requests, in the threshold's own bucket, heavy enough to lead the slow rank if that bucket counted; every
    sixth from op03 has a 305 ms one, just over it. Weights are whole numbers."""
    spans = []
    for i in range(60):
        operation, errors, slow, fast = f"op{i:02d}", (7 * i) % 60, i // 2, 60 - i
        spans.append(_span("svc", operation, base + timedelta(seconds=10), 20.0, weight=float(fast), kind="SERVER"))
        if errors:
            spans.append(_span("svc", operation, base + MINUTE + timedelta(seconds=10), 20.0, error=True, weight=float(errors), kind="SERVER"))
        if slow:
            spans.append(_span("svc", operation, base + 2 * MINUTE + timedelta(seconds=10), 1000.0, weight=float(slow), kind="SERVER"))
        if i % 6 == 0:
            for ms in (300.0, 304.0):
                spans.append(_span("svc", operation, base + 2 * MINUTE + timedelta(seconds=30), ms, weight=40.0, kind="SERVER"))
        if i % 6 == 3:
            spans.append(_span("svc", operation, base + 2 * MINUTE + timedelta(seconds=40), 305.0, weight=2.0, kind="SERVER"))
    spans.append(_span("svc", "op00", base + 2 * MINUTE + timedelta(seconds=20), 2000.0, error=True, weight=1000.0, kind="CLIENT", parent="x"))
    return spans


@pytest.mark.parametrize("all_spans", [False, True], ids=["sli", "all spans"])
async def test_sixty_operations_come_back_as_fifty_and_others(store, all_spans):
    """The 50 operations a rank puts first, each counted by the key's rule over the whole read and ties by
    name, then the other 10 summed: by errors, requests and slow requests, a different 50 each. The call out
    under op00 ranks it nowhere on the served service, and first when every span counts."""
    tenant, base, now = _tenant(), _base(), datetime.now(timezone.utc)
    await store.write_spans(tenant, _sixty_operations(base))
    key, end = OperationKey("svc", None), base + 3 * MINUTE
    out = 1000.0 if all_spans else 0.0  # what the call out adds to op00 by each rank
    on_time, just_over = 80.0, 2.0  # an operation's 300 and 304 ms requests, its 305 ms one
    counted = {
        f"op{i:02d}": {
            "errors": (7 * i) % 60 + out * (i == 0),
            "total": (60 - i) + (7 * i) % 60 + i // 2 + on_time * (i % 6 == 0) + just_over * (i % 6 == 3) + out * (i == 0),
            "slow": i // 2 + just_over * (i % 6 == 3) + out * (i == 0),
        }
        for i in range(60)
    }

    firsts = set()
    for rank in RANKS:
        breakdown = await store.sli_breakdown(tenant, key, base, end, MINUTE, resolution=MINUTE, rank=rank, all_spans=all_spans, now=now)
        ranked = sorted(counted, key=lambda operation: (-counted[operation][rank.by], operation))
        named = [row.operation for row in breakdown.operations]

        assert named == ranked[:50], rank.by
        assert breakdown.other_operations == 10 and breakdown.others is not None and breakdown.others.operation == ""
        assert sum(b.total for b in breakdown.others.buckets) == sum(counted[op]["total"] for op in ranked[50:]), rank.by
        assert [sum(b.total for b in row.buckets) for row in breakdown.operations] == [counted[op]["total"] for op in named]
        _assert_adds_up(breakdown)
        firsts.add(tuple(named[:3]))
        if all_spans:
            assert named[0] == "op00", rank.by
    if not all_spans:
        assert firsts == {("op17", "op34", "op51"), ("op06", "op24", "op42"), ("op57", "op58", "op59")}
        slow = next(r for r in RANKS if r.by == "slow")
        by_slow = await store.sli_breakdown(tenant, key, base, end, MINUTE, resolution=MINUTE, rank=slow, now=now)
        # Ties by name; and 300 and 304 ms are in the threshold's bucket, not slow, or op54 would lead with 107.
        assert [row.operation for row in by_slow.operations][:4] == ["op57", "op58", "op59", "op56"]

    [alone] = (await store.sli_breakdown(
        tenant, OperationKey("svc", "op30"), base, end, MINUTE, resolution=MINUTE, rank=RANKS[0], all_spans=all_spans, now=now,
    )).operations
    assert alone.operation == "op30" and sum(b.total for b in alone.buckets) == counted["op30"]["total"]


async def test_ranks_equal_but_for_the_order_they_were_added_in_tie_and_go_by_name(store):
    """0.1 and 0.2 add up to 0.30000000000000004, a last bit over 0.3, and in another order, as ClickHouse adds in
    parallel, a sum can land either side. Ranks compare to a thousandth of a request, so "z" and "a" tie by every
    rank, on every store, and the one named is "a"."""
    tenant, base, now = _tenant(), _base(), datetime.now(timezone.utc)
    await store.write_spans(tenant, [
        _span("svc", operation, base + timedelta(seconds=seconds), 1000.0, error=True, weight=weight, kind="SERVER")
        for operation, seconds, weight in (("z", 10, 0.1), ("z", 20, 0.2), ("a", 30, 0.3))
    ])

    for rank in RANKS:
        breakdown = await store.sli_breakdown(
            tenant, OperationKey("svc", None), base, base + MINUTE, MINUTE, resolution=MINUTE, rank=rank,
            max_operations=1, now=now,
        )
        assert ([row.operation for row in breakdown.operations], breakdown.other_operations) == (["a"], 1), rank.by
        _assert_adds_up(breakdown)


async def test_a_breakdown_reads_a_charts_bucket_in_its_bars(store):
    """By time and By duration come from the one read. A 15-minute bucket read in minutes is 15 bars that add
    up to the bar the chart drew, histogram included, so its slow weight is the bar's. Three buckets dragged
    and read at the chart's own step are those three bars."""
    tenant, now = _tenant(), datetime.now(timezone.utc)
    start = floor_to(now - 2 * HOUR, HOUR)
    key, quarter = OperationKey("svc", "op"), 15 * MINUTE
    await store.write_spans(tenant, [
        _span("svc", "op", start + timedelta(seconds=97 * i), 20.0 * (1 + i % 25), error=i % 7 == 0, weight=1.0 + i % 3, kind="SERVER")
        for i in range(27)
    ])
    chart = (await store.sli_series(tenant, [key], start, start + 3 * quarter, quarter, with_latency=True, now=now))[key]
    slow = SliRank(by="slow", over_bucket=SLOW_OVER)

    for bucket in chart.buckets:
        bars = (await store.sli_breakdown(
            tenant, key, bucket.start, bucket.start + quarter, MINUTE, resolution=chart.resolution, rank=slow, now=now,
        )).series
        assert [bar.start for bar in bars.buckets] == [bucket.start + i * MINUTE for i in range(15)]
        assert _added_up(bars.buckets) == _added_up([bucket])
        assert histogram.weight_above_bucket(_added_up(bars.buckets)[1], SLOW_OVER) == histogram.weight_above(bucket.latency, 300.0)
    dragged = await store.sli_breakdown(tenant, key, start, start + 3 * quarter, quarter, resolution=chart.resolution, rank=slow, now=now)
    assert [_counted(b) for b in dragged.series.buckets] == [_counted(b) for b in chart.buckets]
    assert sum(b.total for b in chart.buckets) == 54.0  # every request was read


async def test_a_breakdown_is_refused_over_its_limits(store):
    """At most a chart's buckets (400, and one for a start off the step), between 1 and 50 operations named, at
    whole minutes or hours."""
    now, key, rank = floor_to(datetime.now(timezone.utc), MINUTE), OperationKey("svc", None), SliRank(by="errors")
    most = MAX_BREAKDOWN_BUCKETS * MINUTE

    assert MAX_BREAKDOWN_BUCKETS == 401
    assert (await store.sli_breakdown(_tenant(), key, now - most, now, MINUTE, resolution=MINUTE, rank=rank, now=now)).series.buckets[-1].start == now - MINUTE
    with pytest.raises(ValueError):
        await store.sli_breakdown(_tenant(), key, now - most - MINUTE, now, MINUTE, resolution=MINUTE, rank=rank, now=now)
    for max_operations in (0, MAX_BREAKDOWN_OPERATIONS + 1):
        with pytest.raises(ValueError):
            await store.sli_breakdown(
                _tenant(), key, now - HOUR, now, MINUTE, resolution=MINUTE, rank=rank, max_operations=max_operations, now=now,
            )
    with pytest.raises(ValueError):
        await store.sli_breakdown(_tenant(), key, now - HOUR, now, HOUR, resolution=5 * MINUTE, rank=rank, now=now)
    for over_bucket in (-(2**15) - 1, 2**15):  # the stores keep a bucket in 16 bits: past them, a bad request
        with pytest.raises(ValueError):
            SliRank(by="slow", over_bucket=over_bucket)
    assert SliRank(by="slow", over_bucket=2**15 - 1).over_bucket == 2**15 - 1


async def test_a_breakdown_stays_in_the_tenant(store):
    tenant_a, tenant_b, base, now = _tenant(), _tenant(), _base(), datetime.now(timezone.utc)
    await store.write_spans(tenant_a, [_span("svc", "op", base + timedelta(seconds=1), kind="SERVER")])
    await store.write_spans(tenant_b, [  # the same names, other span ids (Postgres keys spans by id alone)
        _span("svc", "op", base + timedelta(seconds=2), error=True, weight=2.0, kind="SERVER"),
        _span("svc", "other", base + timedelta(seconds=3), weight=4.0, kind="SERVER"),
    ])
    for tenant, rows in ((tenant_a, {"op": (1.0, 0.0)}), (tenant_b, {"op": (2.0, 2.0), "other": (4.0, 0.0)})):
        breakdown = await store.sli_breakdown(tenant, OperationKey("svc", None), base, base + MINUTE, MINUTE, resolution=MINUTE, rank=RANKS[0], now=now)
        assert {row.operation: (row.buckets[0].total, row.buckets[0].errors) for row in breakdown.operations} == rows


# --- service edges --------------------------------------------------------------


def _call(
    source: str, target: str | None, end: datetime, *, duration_ms: float = 20.0, client_error: bool = False,
    server_error: bool = False, weight: float = 1.0, attributes: dict | None = None, trace_id: str | None = None,
) -> list[SpanRecord]:
    """A CLIENT span in ``source`` and, with a ``target``, its SERVER child there."""
    client = _span(source, "GET /call", end, duration_ms, error=client_error, weight=weight,
                   trace_id=trace_id, kind="CLIENT", attributes=attributes)
    if target is None:
        return [client]
    server = _span(target, "GET /handle", end - timedelta(milliseconds=1), max(duration_ms - 5, 1.0),
                   error=server_error, weight=weight, trace_id=client.trace_id, parent=client.span_id, kind="SERVER")
    return [client, server]


async def _edges(store, tenant: str, start: datetime, minutes: int = 10) -> dict[tuple[str, str], object]:
    return {(e.source, e.target): e for e in await store.service_edges(tenant, start, start + timedelta(minutes=minutes))}


async def test_a_call_into_another_service_is_an_edge(store):
    tenant, base = _tenant(), _base()
    spans = []
    for i in range(10):
        spans += _call("web", "checkout", base + timedelta(seconds=i), duration_ms=1000.0 if i == 9 else 20.0,
                       client_error=i == 1, server_error=i == 2)
    await store.write_spans(tenant, spans)

    edge = (await _edges(store, tenant, base))[("web", "checkout")]
    assert (edge.kind, edge.calls, edge.errors) == ("service", 10.0, 2.0)  # an error on either side fails a call
    assert edge.latency_p50_ms == pytest.approx(20.0, rel=0.025)  # the client span's duration
    assert edge.latency_p99_ms == pytest.approx(1000.0, rel=0.025)


async def test_a_child_in_the_same_service_is_no_edge(store):
    tenant, base = _tenant(), _base()
    await store.write_spans(tenant, _call("web", "web", base + timedelta(seconds=1)))
    assert await _edges(store, tenant, base) == {}


async def test_calls_to_things_that_send_no_spans_are_leaf_edges(store):
    tenant, base = _tenant(), _base()
    at = base + timedelta(seconds=1)
    await store.write_spans(tenant, [
        *_call("api", None, at, attributes={"db.system": "postgresql", "db.namespace": "orders"}),
        *_call("api", None, at, attributes={"peer.service": "payments-gateway", "server.address": "pay.example.com"}),
        *_call("api", None, at, attributes={"server.address": "cdn.example.com"}),
        *_call("api", None, at, attributes={"messaging.system": "kafka"}),
        *_call("api", None, at),  # nothing names it: no edge
    ])
    edges = await _edges(store, tenant, base)
    assert {target: e.kind for (_, target), e in edges.items()} == {
        "orders": "database", "payments-gateway": "external", "cdn.example.com": "external", "kafka": "messaging",
    }


async def test_a_called_service_that_sends_spans_is_a_service_whatever_the_client_names_it(store):
    tenant, base = _tenant(), _base()
    await store.write_spans(tenant, _call("web", "checkout", base + timedelta(seconds=1),
                                          attributes={"peer.service": "checkout-lb"}))
    edges = await _edges(store, tenant, base)
    assert list(edges) == [("web", "checkout")] and edges[("web", "checkout")].kind == "service"


async def test_edges_count_sampling_weights_and_most_calls_come_first(store):
    tenant, base = _tenant(), _base()
    await store.write_spans(tenant, [
        *_call("web", "search", base + timedelta(seconds=1), weight=4.0),
        *_call("web", "checkout", base + timedelta(seconds=2)),
    ])
    edges = await store.service_edges(tenant, base, base + timedelta(minutes=10))
    assert [(e.target, e.calls) for e in edges] == [("search", 4.0), ("checkout", 1.0)]


async def test_edges_count_client_spans_in_the_window_and_their_earlier_children(store):
    tenant, base = _tenant(), _base()
    start = base + timedelta(minutes=10)
    long_call = _call("web", "reports", start + timedelta(seconds=30), duration_ms=120_000.0)
    long_call[1] = long_call[1].model_copy(update={"end_time": start - timedelta(minutes=1)})  # child ended before the window
    await store.write_spans(tenant, [
        *_call("web", "checkout", start - timedelta(seconds=1)),  # before the window
        *long_call,
        *_call("web", "checkout", start + timedelta(minutes=10)),  # at the end: excluded
    ])
    edges = await _edges(store, tenant, start)
    assert {key: e.calls for key, e in edges.items()} == {("web", "reports"): 1.0}


async def test_two_tenants_edges_never_mix(store):
    tenant_a, tenant_b, base = _tenant(), _tenant(), _base()
    trace = uuid.uuid4().hex
    await store.write_spans(tenant_a, _call("web", "checkout", base + timedelta(seconds=1), trace_id=trace))
    await store.write_spans(tenant_b, _call("web", "billing", base + timedelta(seconds=1), trace_id=trace))
    assert list(await _edges(store, tenant_a, base)) == [("web", "checkout")]
    assert list(await _edges(store, tenant_b, base)) == [("web", "billing")]


async def test_edges_cover_an_hour_at_most(store):
    with pytest.raises(ValueError):
        await store.service_edges(_tenant(), _base(), _base() + timedelta(hours=1, seconds=1))


# --- isolation, duplicates, outages, limits -------------------------------------------


async def test_two_tenants_with_the_same_ids_never_mix(store):
    tenant_a, tenant_b, base = _tenant(), _tenant(), _base()
    trace = uuid.uuid4().hex
    attrs = {"agenttel.baseline.latency_p99_ms": 100}
    await store.write_spans(tenant_a, [
        _span("svc", "op", base + timedelta(seconds=1), 10.0, trace_id=trace, attributes=attrs),
    ])
    await store.write_spans(tenant_b, [
        # Same service, operation and trace id, different values. (Span ids differ:
        # the legacy Postgres spans table keys on the span id alone.)
        _span("svc", "op", base + timedelta(seconds=2), 999.0, error=True, trace_id=trace,
              attributes={"agenttel.baseline.latency_p99_ms": 999}),
        _span("svc", "op", base + timedelta(seconds=3), 999.0, error=True, trace_id=trace),
    ])
    now = datetime.now(timezone.utc)
    for tenant, total, errors in ((tenant_a, 1.0, 0.0), (tenant_b, 2.0, 2.0)):
        await store.write_logs(tenant, [LogRecord(timestamp=now - timedelta(minutes=1), service_name="svc",
                                                  body=f"log of {tenant}", trace_id=trace)])
        await store.write_metric_points(tenant, [MetricPoint(service_name="svc", metric_name="m",
                                                             timestamp=base, value=total)])
        key = OperationKey("svc", "op")
        [bucket] = (await store.sli_series(tenant, [key], base, base + MINUTE, MINUTE))[key].buckets
        assert (bucket.total, bucket.errors) == (total, errors)
        assert len(await store.get_trace(tenant, trace)) == int(total)
        [summary] = await store.find_traces(tenant, TraceQuery(start=base, end=now))
        assert summary.span_count == int(total)
        [log] = await store.search_logs(tenant, LogQuery(start=base, end=now))
        assert log.body == f"log of {tenant}"
        [point] = await store.metric_series(tenant, "svc", None, "m", base, base + MINUTE, MINUTE)
        assert point.sum == total
        activity = await store.operation_activity(tenant, base)
        assert activity[key].span_count == total
    a_latest = (await store.operation_activity(tenant_a, base))[OperationKey("svc", "op")].latest
    assert a_latest == {"agenttel.baseline.latency_p99_ms": 100}


async def test_the_same_span_id_in_two_tenants_keeps_both(store, request):
    if isinstance(store, PostgresTelemetryStore):
        # The legacy spans table keys on the span id alone.
        request.applymarker(pytest.mark.xfail(reason="Postgres spans key is the span id", strict=True))
    tenant_a, tenant_b, base = _tenant(), _tenant(), _base()
    trace, span_id = uuid.uuid4().hex, uuid.uuid4().hex[:16]
    for tenant in (tenant_a, tenant_b):
        await store.write_spans(tenant, [_span("svc", "op", base, trace_id=trace, span_id=span_id)])
    for tenant in (tenant_a, tenant_b):
        assert len(await store.get_trace(tenant, trace)) == 1


async def test_a_batch_resent_with_the_same_token_is_stored_once(store):
    tenant, base = _tenant(), _base()
    batch = [_span("svc", "op", base + timedelta(seconds=i)) for i in range(3)]
    await store.write_spans(tenant, batch, dedup_token="batch-1")
    await store.write_spans(tenant, batch, dedup_token="batch-1")
    logs = [LogRecord(timestamp=datetime.now(timezone.utc) - timedelta(minutes=1), service_name="svc", body="once")]
    await store.write_logs(tenant, logs, dedup_token="logs-1")
    await store.write_logs(tenant, logs, dedup_token="logs-1")

    key = OperationKey("svc", "op")
    [bucket] = (await store.sli_series(tenant, [key], base, base + MINUTE, MINUTE))[key].buckets
    assert bucket.total == 3.0
    assert len(await store.search_logs(tenant, LogQuery())) == 1


async def test_a_metric_batch_resent_with_the_same_token_is_stored_once(store, request):
    if isinstance(store, PostgresTelemetryStore):
        # metrics_timeseries has no key to dedup on; ClickHouse (the default) and memory do.
        request.applymarker(pytest.mark.xfail(reason="Postgres metric points aren't deduplicated", strict=True))
    tenant, base = _tenant(), _base()
    points = [MetricPoint(service_name="svc", metric_name="m", timestamp=base + timedelta(seconds=i), value=1.0)
              for i in range(3)]
    await store.write_metric_points(tenant, points, dedup_token="points-1")
    await store.write_metric_points(tenant, points, dedup_token="points-1")
    [bucket] = await store.metric_series(tenant, "svc", None, "m", base, base + MINUTE, MINUTE)
    assert bucket.count == 3


async def test_a_short_minute_retention_reads_older_ranges_from_hours(store):
    """Minute data kept 3 days: a 6-day window still counts a span from 5 days ago."""
    tenant, now = _tenant(), datetime.now(timezone.utc)
    await store.write_spans(tenant, [_span("svc", "op", now - timedelta(days=5))])
    await store.apply_retention(RetentionSettings(minute_rollup_days=3))
    key = OperationKey("svc", "op")
    assert (await store.sli_window(tenant, [key], now - timedelta(days=6), now))[key].total == 1.0
    series = (await store.sli_series(tenant, [key], now - timedelta(days=6), now, timedelta(days=1)))[key]
    assert sum(b.total for b in series.buckets) == 1.0


async def test_a_series_shows_nothing_past_retention(store):
    tenant, now = _tenant(), datetime.now(timezone.utc)
    await store.write_spans(tenant, [
        _span("svc", "op", now - timedelta(days=2)),
        _span("svc", "op", now - timedelta(hours=1)),
    ])
    await store.apply_retention(RetentionSettings(raw_days=1, log_days=1, minute_rollup_days=1, hourly_rollup_days=1))
    key = OperationKey("svc", "op")
    series = (await store.sli_series(tenant, [key], now - timedelta(days=3), now, HOUR))[key]
    assert sum(b.total for b in series.buckets) == 1.0  # the span from 2 days ago has expired


async def test_limits_are_enforced(store):
    tenant, base = _tenant(), _base()
    keys = [OperationKey("svc", f"op{i}") for i in range(MAX_KEYS_PER_CALL + 1)]
    with pytest.raises(ValueError):
        await store.sli_series(tenant, keys, base, base + MINUTE, MINUTE)
    with pytest.raises(ValueError):
        await store.find_traces(tenant, TraceQuery(limit=101))
    with pytest.raises(ValueError):
        await store.search_logs(tenant, LogQuery(limit=501))
    with pytest.raises(ValueError):
        await store.find_traces(tenant, TraceQuery(start=base - timedelta(days=8), end=base))


# --- lookups ----------------------------------------------------------------------


async def test_find_traces_recent_slow_failed_and_by_service(store):
    tenant, base = _tenant(), _base()
    now = datetime.now(timezone.utc)

    def trace(service: str, offset_min: int, duration: float, error: bool = False) -> list[SpanRecord]:
        trace_id = uuid.uuid4().hex
        root_end = base + timedelta(minutes=offset_min)
        root = _span(service, "root", root_end, duration, error=error, trace_id=trace_id, span_id=uuid.uuid4().hex[:16])
        child = _span("db", "query", root_end - timedelta(milliseconds=1), 5.0, trace_id=trace_id, parent=root.span_id)
        return [root, child]

    fast, slow, failed = trace("api", 1, 50.0), trace("api", 2, 2000.0), trace("web", 3, 80.0, error=True)
    await store.write_spans(tenant, fast + slow + failed)
    window = {"start": base, "end": now}

    recent = await store.find_traces(tenant, TraceQuery(**window))
    assert [t.trace_id for t in recent] == [failed[0].trace_id, slow[0].trace_id, fast[0].trace_id]
    assert recent[1].root_service == "api" and recent[1].root_operation == "root"
    assert recent[1].services == ["api", "db"] and recent[1].span_count == 2

    assert [t.trace_id for t in await store.find_traces(tenant, TraceQuery(min_duration_ms=1000, **window))] == [
        slow[0].trace_id,
    ]
    assert [t.trace_id for t in await store.find_traces(tenant, TraceQuery(errors_only=True, **window))] == [
        failed[0].trace_id,
    ]
    assert len(await store.find_traces(tenant, TraceQuery(service_name="web", **window))) == 1
    assert len(await store.find_traces(tenant, TraceQuery(limit=2, **window))) == 2


def _ids(spans: list[SpanRecord]) -> list[str]:
    return [s.span_id for s in spans]


async def test_find_spans_filters_each_span_on_itself(store):
    """Not on its trace: a trace that failed elsewhere doesn't make accounts' span an error."""
    tenant, base = _tenant(), _base()
    trace = uuid.uuid4().hex
    fine = _span("accounts", "read", base + timedelta(minutes=1), 20.0, trace_id=trace)
    failed = _span("checkout", "pay", base + timedelta(minutes=2), 3000.0, error=True, trace_id=trace)
    slow = _span("accounts", "scan", base + timedelta(minutes=3), 1500.0)
    broken = _span("accounts", "write", base + timedelta(minutes=4), 30.0, error=True)
    await store.write_spans(tenant, [fine, failed, slow, broken])
    window = {"start": base, "end": base + timedelta(minutes=5)}

    assert _ids(await store.find_spans(tenant, SpanQuery(**window))) == _ids([broken, slow, failed, fine])
    assert _ids(await store.find_spans(tenant, SpanQuery(errors_only=True, **window))) == _ids([broken, failed])
    assert _ids(await store.find_spans(tenant, SpanQuery(service_name="accounts", errors_only=True, **window))) == _ids([broken])
    assert _ids(await store.find_spans(tenant, SpanQuery(min_duration_ms=1500, order=SpanOrder.SLOWEST, **window))) == _ids([failed, slow])
    assert _ids(await store.find_spans(tenant, SpanQuery(service_name="accounts", min_duration_ms=1500, **window))) == _ids([slow])
    assert await store.find_spans(tenant, SpanQuery(service_name="nobody", **window)) == []


async def test_find_spans_keeps_the_slowest_or_newest_of_all_of_them(store):
    tenant, base = _tenant(), _base()
    spans = [_span("svc", "op", base + timedelta(seconds=n), 100.0 + n) for n in range(30)]
    slowest_and_oldest = _span("svc", "op", base - timedelta(minutes=1), 60_000.0)
    await store.write_spans(tenant, [*spans, slowest_and_oldest])
    window = {"start": base - timedelta(minutes=2), "end": base + timedelta(minutes=1)}

    slowest = await store.find_spans(tenant, SpanQuery(order=SpanOrder.SLOWEST, limit=3, **window))
    assert _ids(slowest) == _ids([slowest_and_oldest, spans[29], spans[28]])
    newest = await store.find_spans(tenant, SpanQuery(limit=3, **window))
    assert _ids(newest) == _ids([spans[29], spans[28], spans[27]])


def _ids_by(trace: int, span: int, prefix: str) -> dict[str, str]:
    """A trace id and a span id that sort by ``trace`` and ``span``, after a prefix of the test's own:
    Postgres keys spans by the span id alone."""
    return {"trace_id": f"{prefix}{trace:020x}", "span_id": f"{prefix}{span:04x}"}


async def test_find_spans_breaks_ties_the_same_way(store):
    """Spans that ended at once go by trace id, then span id, both descending, newest or slowest."""
    tenant, base, prefix = _tenant(), _base(), uuid.uuid4().hex[:12]
    end = base + timedelta(minutes=1)
    spans = [
        _span("svc", "op", end, 100.0, **_ids_by(trace, span, prefix))
        for trace, span in ((1, 0), (1, 5), (2, 3), (0, 9), (2, 1))
    ]
    await store.write_spans(tenant, spans)
    window = {"start": base, "end": end + timedelta(seconds=1)}
    for order in SpanOrder:
        found = await store.find_spans(tenant, SpanQuery(order=order, limit=4, **window))
        assert _ids(found) == [spans[2].span_id, spans[4].span_id, spans[1].span_id, spans[0].span_id], order


async def test_find_spans_reads_start_to_end_by_when_a_span_ended(store):
    tenant, base = _tenant(), _base()
    start, end = base + timedelta(minutes=1), base + timedelta(minutes=2)
    before = _span("svc", "op", start - timedelta(microseconds=1))
    at_start = _span("svc", "op", start, 30_000.0)  # began before the window: it counts by its end
    inside = _span("svc", "op", start + timedelta(seconds=1))
    at_end = _span("svc", "op", end)
    await store.write_spans(tenant, [before, at_start, inside, at_end])
    assert _ids(await store.find_spans(tenant, SpanQuery(start=start, end=end))) == _ids([inside, at_start])


async def test_find_spans_stays_in_the_tenant(store):
    tenant_a, tenant_b, base = _tenant(), _tenant(), _base()
    trace = uuid.uuid4().hex
    mine = _span("svc", "op", base + timedelta(minutes=1), error=True, trace_id=trace)
    theirs = _span("svc", "op", base + timedelta(minutes=1), error=True, trace_id=trace)
    await store.write_spans(tenant_a, [mine])
    await store.write_spans(tenant_b, [theirs])
    window = {"start": base, "end": base + timedelta(minutes=2)}
    for query in (
        SpanQuery(**window),
        SpanQuery(service_name="svc", errors_only=True, **window),
        SpanQuery(service_name="svc", operation_name="op", entry_only=True, weighted_only=True, **window),
        SpanQuery(service_name="svc", operation_name="op", over_bucket=SLOW_OVER - 64, order=SpanOrder.SLOWEST, **window),
    ):
        assert _ids(await store.find_spans(tenant_a, query)) == _ids([mine])
        assert _ids(await store.find_spans(tenant_b, query)) == _ids([theirs])
        for tenant in (tenant_a, tenant_b):
            assert (await store.count_spans(tenant, query, by=SpanGroupBy.STATUS)).spans == 1


async def test_find_spans_returns_a_span_as_written(store):
    tenant, base = _tenant(), _base()
    span = _span(
        "svc", "op", base + timedelta(minutes=1), 250.0, error=True,
        parent="abc", attributes={"http.route": "/x"}, resource={"service.version": "1"},
    )
    await store.write_spans(tenant, [span])
    [found] = await store.find_spans(tenant, SpanQuery(start=base, end=base + timedelta(minutes=2)))
    assert found == (await store.get_trace(tenant, span.trace_id))[0]
    assert found.parent_span_id == "abc" and found.duration_ms == 250.0 and found.is_error
    assert found.attributes["http.route"] == "/x" and found.resource_attributes["service.version"] == "1"


async def test_find_spans_counts_a_span_from_a_retried_batch_once(store):
    tenant, base = _tenant(), _base()
    span = _span("svc", "op", base + timedelta(minutes=1))
    await store.write_spans(tenant, [span])
    await store.write_spans(tenant, [span])
    assert _ids(await store.find_spans(tenant, SpanQuery(start=base, end=base + timedelta(minutes=2)))) == [span.span_id]


async def test_find_spans_holds_the_limits_of_a_lookup(store):
    tenant, base = _tenant(), _base()
    with pytest.raises(ValueError):
        await store.find_spans(tenant, SpanQuery(limit=101))
    with pytest.raises(ValueError):
        await store.find_spans(tenant, SpanQuery(limit=0))
    with pytest.raises(ValueError):
        await store.find_spans(tenant, SpanQuery(start=base - timedelta(days=8), end=base))
    with pytest.raises(ValueError):
        SpanQuery(operation_name="op")  # an operation is one of a service's
    with pytest.raises(ValueError):
        SpanQuery(service_name="svc", over_bucket=2**15)  # the stores keep a bucket in 16 bits


# --- raw spans by an SLI's own rules: what a chart's bar counted, span by span -------------------------


async def test_find_spans_by_operation_and_entry_only(store):
    """One operation of a service, and of its spans only what a served key counts: a SERVER, CONSUMER or
    unknown-kind span with a parent or without, or an INTERNAL root (series.py); never a call out or an
    INTERNAL child. The same name in another service, and another operation, are other keys."""
    tenant, base = _tenant(), _base()
    end = base + timedelta(minutes=1)
    spans = [
        _span("svc", "pay", end - timedelta(seconds=i), kind=kind, parent=parent)
        for i, (kind, parent) in enumerate(
            (kind, parent) for kind in ("SERVER", "CONSUMER", "", "SOMETHING", "INTERNAL", "CLIENT", "PRODUCER")
            for parent in ("", "p")
        )
    ]
    refund, elsewhere = _span("svc", "refund", end, kind="SERVER"), _span("other", "pay", end, kind="SERVER")
    await store.write_spans(tenant, [*spans, refund, elsewhere])
    window = {"start": base, "end": end + MINUTE, "limit": 100}
    entries = [s.span_id for s in spans if is_entry_span(s.span_kind, s.parent_span_id)]
    assert len(entries) == 9  # four deciding kinds, with a parent and without, and the INTERNAL root

    operation = SpanQuery(service_name="svc", operation_name="pay", **window)
    assert sorted(_ids(await store.find_spans(tenant, operation))) == sorted(_ids(spans))
    served = operation.model_copy(update={"entry_only": True})
    assert sorted(_ids(await store.find_spans(tenant, served))) == sorted(entries)
    whole = SpanQuery(service_name="svc", entry_only=True, **window)
    assert sorted(_ids(await store.find_spans(tenant, whole))) == sorted([*entries, refund.span_id])
    assert _ids(await store.find_spans(tenant, SpanQuery(service_name="svc", operation_name="none", **window))) == []


async def test_a_span_in_the_thresholds_bucket_is_not_a_bad_span(store):
    """A 300 ms SLO's slow spans are the ones its bars count slow: in a histogram bucket above 300 ms's,
    whose top is 304.437 ms. 300 and 304 ms are on time, 305 ms is slow, as the series counts them. Above
    the zero bucket is every span over 0.001 ms; above the top bucket, none."""
    tenant, base = _tenant(), _base()
    end, key = base + timedelta(minutes=1), OperationKey("svc", "op")
    durations = [0.0, 12.0, 300.0, 304.0, 305.0, 2000.0]
    await store.write_spans(tenant, [_span("svc", "op", end - timedelta(seconds=i), ms) for i, ms in enumerate(durations)])
    window = {"service_name": "svc", "start": base, "end": end + MINUTE, "order": SpanOrder.SLOWEST}

    async def slow(over_bucket: int) -> list[float]:
        return [s.duration_ms for s in await store.find_spans(tenant, SpanQuery(over_bucket=over_bucket, **window))]

    assert await slow(SLOW_OVER) == [2000.0, 305.0]
    [bucket] = (await store.sli_series(tenant, [key], base, base + 2 * MINUTE, 2 * MINUTE, with_latency=True))[key].buckets
    assert histogram.weight_above_bucket(bucket.latency, SLOW_OVER) == 2.0
    assert await slow(histogram.ZERO_BUCKET) == [2000.0, 305.0, 304.0, 300.0, 12.0]
    assert await slow(2**15 - 1) == []


async def test_find_spans_leaves_out_what_weighs_nothing(store):
    tenant, base = _tenant(), _base()
    end = base + timedelta(minutes=1)
    weighed, nothing = _span("svc", "op", end, weight=0.5), _span("svc", "op", end, weight=0.0)
    await store.write_spans(tenant, [weighed, nothing])
    window = {"service_name": "svc", "start": base, "end": end + MINUTE}
    assert sorted(_ids(await store.find_spans(tenant, SpanQuery(**window)))) == sorted(_ids([weighed, nothing]))
    assert _ids(await store.find_spans(tenant, SpanQuery(weighted_only=True, **window))) == [weighed.span_id]


async def test_find_spans_orders_newest_and_slowest_and_lists_a_retried_span_once(store):
    """Newest by when a span ended, slowest by its duration, then newest; a span stored twice by a batch
    sent again without its token is one span, and the limit counts it once."""
    tenant, base, prefix = _tenant(), _base(), uuid.uuid4().hex[:12]
    end = base + timedelta(minutes=1)
    spans = [
        _span("svc", "op", end - timedelta(seconds=s), ms, error=True, **_ids_by(trace, n, prefix))
        for n, (s, ms, trace) in enumerate(((0, 10.0, 1), (0, 900.0, 0), (5, 900.0, 3), (9, 50.0, 2), (3, 2000.0, 4)))
    ]
    await store.write_spans(tenant, spans)
    await store.write_spans(tenant, spans[:1])
    query = SpanQuery(service_name="svc", operation_name="op", errors_only=True, start=base, end=end + MINUTE, limit=3)

    assert _ids(await store.find_spans(tenant, query)) == _ids([spans[0], spans[1], spans[4]])
    slowest = query.model_copy(update={"order": SpanOrder.SLOWEST, "limit": 5})
    assert _ids(await store.find_spans(tenant, slowest)) == _ids([spans[4], spans[1], spans[2], spans[3], spans[0]])


async def test_raw_span_reads_plan_against_the_callers_now(store, late_store_clock):
    """Without a range a lookup reads the hour before the caller's now, not before the store's clock read a
    moment later: a span 2 ms inside that hour is in it, and one 2 ms after the caller's now isn't."""
    tenant, now = _tenant(), late_store_clock
    inside = _span("svc", "op", now - HOUR + timedelta(milliseconds=2))
    after = _span("svc", "op", now + timedelta(milliseconds=2))
    await store.write_spans(tenant, [inside, after])

    assert _ids(await store.find_spans(tenant, SpanQuery(service_name="svc"), now=now)) == [inside.span_id]
    on_a_budget = await store.find_spans(tenant, SpanQuery(service_name="svc"), now=now, budget=DRILL_SPANS_SECONDS)
    assert _ids(on_a_budget) == [inside.span_id]
    assert (await store.count_spans(tenant, SpanQuery(service_name="svc"), now=now)).spans == 1


def _a_service_and_a_job(base: datetime) -> list[SpanRecord]:
    """"shop" serves (SERVER and CONSUMER spans, with its calls out, inner work and a job's runs), so its SLI
    counts its entry spans; "batch" only calls out and works inside, so its SLI counts every span. Failures
    and durations either side of 300 ms's bucket among every kind, sampled weights, some weighing nothing."""
    spans = []
    for i in range(60):
        when, operation = base + timedelta(seconds=10 * i + 1), ("pay", "refund")[i % 2]
        kind, parent = (("SERVER", "p"), ("CLIENT", "p"), ("INTERNAL", ""), ("INTERNAL", "p"), ("CONSUMER", ""))[i % 5]
        ms, weight = (12.0, 300.0, 304.0, 305.0, 950.0, 2000.0)[i % 6], (1.0, 2.0, 0.5, 0.0)[i % 4]
        spans.append(_span("shop", operation, when, ms, error=i % 3 == 0, weight=weight, kind=kind, parent=parent))
        spans.append(_span("batch", operation, when, ms, error=i % 3 == 1, weight=weight, kind=("CLIENT", "INTERNAL")[i % 2], parent="p"))
    return spans


@pytest.mark.parametrize("service", ["shop", "batch"], ids=["served", "every span"])
@pytest.mark.parametrize(("bad", "operation"), [
    ("availability", "pay"), ("availability", None), ("latency", "pay"), ("slow", None),
], ids=["availability of an operation", "availability of a service", "latency of an operation", "slow in a service"])
async def test_bad_spans_add_up_to_the_slis_bad_count(store, bad, operation, service):
    """The spans an SLO counts bad, found by its rules (definition.bad_spans, and the read's sli_set for which
    of a key's spans count), weigh what sli_counts counts bad in the bucket: a drill-down's list covers its
    bar. A latency SLO is on an operation; a whole service's slow requests (the service page's) are its spans
    in a bucket above 300 ms's, the same rule."""
    tenant, base = _tenant(), _base()
    end, key = base + 10 * MINUTE, OperationKey(service, operation)
    await store.write_spans(tenant, _a_service_and_a_job(base))
    [bucket] = (await store.sli_series(tenant, [key], base, end, 10 * MINUTE, with_latency=True))[key].buckets
    if bad == "slow":
        errors_only, over_bucket = False, SLOW_OVER
        expected = histogram.weight_above_bucket(bucket.latency, SLOW_OVER)
    else:
        slo = SloDefinition(
            id=str(uuid.uuid4()), name="n", service_name=service, operation_name=operation,
            slo_type=SloType(bad), target=0.95 if bad == "availability" else 300.0,
        )
        rule = bad_spans(slo)
        errors_only, over_bucket, expected = rule.errors_only, rule.over_bucket, sli_counts(slo, bucket).bad
    query = SpanQuery(
        service_name=service, operation_name=operation, entry_only=bucket.sli_set == SliSet.SERVED, start=base, end=end,
        errors_only=errors_only, over_bucket=over_bucket, weighted_only=True, limit=100,
    )

    count = await store.count_spans(tenant, query)
    found = await store.find_spans(tenant, query)

    assert bucket.sli_set == (SliSet.SERVED if service == "shop" else SliSet.ALL)
    assert expected > 0 and count.weight == pytest.approx(expected)
    assert math.fsum(span.sample_weight for span in found) == pytest.approx(expected)
    assert len(found) == count.spans and not count.capped


@pytest.mark.parametrize("bad", ["availability", "latency"])
async def test_a_retried_batchs_duplicates_count_as_the_bar_counts_them(store, bad):
    """Part of a batch sent again without its token. Postgres keeps one copy of a span; memory and ClickHouse
    keep both, and their rollups count both. count_spans counts every row a store keeps, so on each its weight
    is the bar's bad count, as many rows as it keeps, counted and by status: a count that dropped duplicates
    would weigh less than the bar and say not_kept of a bucket whose spans are all there. The list (find_spans)
    still shows each span once."""
    tenant, base = _tenant(), _base()
    end, key = base + 10 * MINUTE, OperationKey("svc", "pay")
    batch = [
        _span("svc", "pay", base + timedelta(seconds=10 * i + 1), 20.0 + 100.0 * (i % 4), error=i % 3 == 0,
              weight=(1.0, 2.5)[i % 2], kind="SERVER")
        for i in range(12)
    ]
    await store.write_spans(tenant, batch)
    await store.write_spans(tenant, batch[:5])
    [bucket] = (await store.sli_series(tenant, [key], base, end, 10 * MINUTE, with_latency=True))[key].buckets
    slo = SloDefinition(
        id=str(uuid.uuid4()), name="n", service_name="svc", operation_name="pay", slo_type=SloType(bad),
        target=0.95 if bad == "availability" else 300.0,
    )
    rule = bad_spans(slo)
    query = SpanQuery(
        service_name="svc", operation_name="pay", entry_only=bucket.sli_set == SliSet.SERVED, start=base, end=end,
        errors_only=rule.errors_only, over_bucket=rule.over_bucket, weighted_only=True, limit=100,
    )
    is_bad = (lambda span: span.is_error) if bad == "availability" else (lambda span: span.duration_ms > 304.5)
    kept = batch + ([] if store.name == "postgres" else batch[:5])

    assert bucket.total == pytest.approx(sum(span.sample_weight for span in kept))
    for by in (None, SpanGroupBy.STATUS):
        count = await store.count_spans(tenant, query, by=by)
        assert count.weight == pytest.approx(sli_counts(slo, bucket).bad), by
        assert count.weight == pytest.approx(sum(span.sample_weight for span in kept if is_bad(span))), by
        assert count.spans == sum(1 for span in kept if is_bad(span)), by
    assert sorted(_ids(await store.find_spans(tenant, query))) == sorted(span.span_id for span in batch if is_bad(span))


async def test_a_count_stops_at_its_cap(store):
    tenant, base = _tenant(), _base()
    await store.write_spans(tenant, [_span("svc", "op", base + timedelta(seconds=i), error=True, weight=2.0) for i in range(12)])
    query = SpanQuery(service_name="svc", errors_only=True, start=base, end=base + MINUTE)

    assert await store.count_spans(tenant, query) == SpanCount(spans=12, weight=24.0, heaviest=2.0, capped=False)
    capped = await store.count_spans(tenant, query, cap=5)
    assert (capped.spans, capped.weight, capped.capped) == (5, 10.0, True)
    grouped = await store.count_spans(tenant, query, by=SpanGroupBy.STATUS, cap=5)
    assert (grouped.spans, grouped.capped, [(g.scheme, g.code, g.spans) for g in grouped.groups]) == (5, True, [(None, None, 5)])
    for cap in (0, MAX_SPAN_COUNT + 1):
        with pytest.raises(ValueError):
            await store.count_spans(tenant, query, cap=cap)


@pytest.mark.parametrize("store", ["postgres", "clickhouse"], indirect=True)
async def test_a_count_over_its_time_is_a_limit_error(store, monkeypatch):
    """A count that would run past SPAN_COUNT_SECONDS stops there and says so, rather than return what it had
    counted by then, which would look whole. Made slow here with a sleep beside it, and its time lowered."""
    if isinstance(store, PostgresTelemetryStore):
        monkeypatch.setattr(postgres_module, "SPAN_COUNT_SECONDS", 0.05)
        for name in ("_COUNT_SPANS_SQL", "_COUNT_SPANS_BY_STATUS_SQL"):
            slowed = f"SELECT q.* FROM ({getattr(postgres_module, name)}) AS q, (SELECT pg_sleep(5)) AS slow"
            monkeypatch.setattr(postgres_module, name, slowed)
    else:
        monkeypatch.setattr(clickhouse_module, "SPAN_COUNT_SECONDS", 1)
        for templates in (clickhouse_queries.COUNT_SPANS, clickhouse_queries.COUNT_SPANS_BY_STATUS):
            for shape, sql in list(templates.items()):
                slowed = (f"SELECT q.* FROM ({sql}) AS q, "
                          "(SELECT sum(sleepEachRow(0.3)) FROM numbers(20) SETTINGS max_block_size = 1) AS slow")
                monkeypatch.setitem(templates, shape, slowed)
    tenant = _tenant()
    await store.write_spans(tenant, [_span("svc", "op", datetime.now(timezone.utc) - MINUTE)])

    for by in (None, SpanGroupBy.STATUS):
        started = time.perf_counter()
        with pytest.raises(TelemetryQueryLimitError):
            await store.count_spans(tenant, SpanQuery(service_name="svc"), by=by)
        assert time.perf_counter() - started < 4, by


@pytest.mark.parametrize("store", ["postgres", "clickhouse"], indirect=True)
async def test_a_lookup_on_a_budget_keeps_to_it_over_all_its_reads(store, monkeypatch):
    """A drill-down's lookup runs within the seconds it's given, all its reads together, and past them says so
    rather than return part of a list. On ClickHouse each of its two reads fits the budget alone, and the
    second runs out of what the first left. Made slow here with sleeps beside its reads."""
    found = []
    if isinstance(store, PostgresTelemetryStore):
        budget, real = 0.3, postgres_module._find_spans_sql

        def slowed(*args):
            sql, params = real(*args)
            return f"SELECT q.* FROM ({sql}) AS q, (SELECT pg_sleep(1)) AS slow", params

        monkeypatch.setattr(postgres_module, "_find_spans_sql", slowed)
    else:
        budget = 1.5
        for templates, rows in ((clickhouse_queries.FIND_SPAN_KEYS, 2), (clickhouse_queries.FIND_SPAN_ROWS, 4)):
            for shape, sql in list(templates.items()):
                slowed = (f"SELECT q.* FROM ({sql}) AS q, "
                          f"(SELECT sum(sleepEachRow(0.3)) FROM numbers({rows}) SETTINGS max_block_size = 1) AS slow")
                monkeypatch.setitem(templates, shape, slowed)
        real_query = store._query

        async def reading(sql, params, *, settings=None):
            rows = await real_query(sql, params, settings=settings)
            found.append(len(rows))
            return rows

        monkeypatch.setattr(store, "_query", reading)
    tenant = _tenant()
    await store.write_spans(tenant, [_span("svc", "op", datetime.now(timezone.utc) - MINUTE)])

    started = time.perf_counter()
    with pytest.raises(TelemetryQueryLimitError):
        await store.find_spans(tenant, SpanQuery(service_name="svc"), budget=budget)
    assert time.perf_counter() - started < budget + 1.5
    if not isinstance(store, PostgresTelemetryStore):
        assert found == [1]  # the first read fitted; the second ran out of what it left


async def test_status_codes_group_alike(store):
    """By status, every store counts a span under the same code, as ClickHouse's columns hold it: 503, 503.0,
    "503" and "503.0" under either HTTP key are one group; a gRPC code goes over the HTTP 200 it came on; a
    bool, other text, a fraction or a code out of range is no code. Heaviest first."""
    tenant, base = _tenant(), _base()
    await store.write_spans(tenant, [
        _span("svc", "op", base + timedelta(seconds=i), error=True, weight=1.0 + i % 2, attributes=attributes)
        for i, (attributes, _) in enumerate(STATUS_CASES)
    ])
    expected: dict[tuple, tuple[int, float]] = {}
    for i, (_, columns) in enumerate(STATUS_CASES):
        spans, weight = expected.get(status_of(*codes(columns)), (0, 0.0))
        expected[status_of(*codes(columns))] = (spans + 1, weight + 1.0 + i % 2)

    count = await store.count_spans(
        tenant, SpanQuery(service_name="svc", errors_only=True, start=base, end=base + MINUTE), by=SpanGroupBy.STATUS,
    )

    assert {(g.scheme, g.code): (g.spans, g.weight) for g in count.groups} == expected
    assert expected[("http", 503)][0] == 9  # four ways of writing it under each key, and "0503"
    assert [g.weight for g in count.groups] == sorted((g.weight for g in count.groups), reverse=True)
    assert (count.spans, count.weight) == (len(STATUS_CASES), sum(weight for _, weight in expected.values()))


async def test_search_logs_filters_and_orders_newest_first(store):
    tenant = _tenant()
    now = datetime.now(timezone.utc)
    await store.write_logs(tenant, [
        LogRecord(timestamp=now - timedelta(minutes=3), service_name="api", body="Payment declined",
                  severity_text="ERROR", severity_number=17, trace_id="t1"),
        LogRecord(timestamp=now - timedelta(minutes=2), service_name="api", body="all good",
                  severity_text="INFO", severity_number=9),
        LogRecord(timestamp=now - timedelta(minutes=1), service_name="web", body="payment retried",
                  severity_text="WARN", severity_number=13, attributes={"attempt": 2}),
    ])
    everything = await store.search_logs(tenant, LogQuery())
    assert [r.body for r in everything] == ["payment retried", "all good", "Payment declined"]
    assert everything[0].attributes == {"attempt": 2}
    assert [r.body for r in await store.search_logs(tenant, LogQuery(text="PAYMENT"))] == [
        "payment retried", "Payment declined",
    ]
    assert [r.body for r in await store.search_logs(tenant, LogQuery(min_severity_number=13))] == [
        "payment retried", "Payment declined",
    ]
    assert [r.body for r in await store.search_logs(tenant, LogQuery(service_name="api", trace_id="t1"))] == [
        "Payment declined",
    ]


async def test_logs_round_trip_structured_attributes_and_a_json_body(store):
    """A log's lists and maps come back as JSON text, as a span's do, and its body as written."""
    tenant = _tenant()
    body = '{"count":3,"msg":"café 错误","object":{"kind":"Pod","ports":[80,443]},"type":"Warning"}'
    resource = {"k8s.pod.labels": '{"app": "web"}', "service.version": "1"}
    await store.write_logs(tenant, [LogRecord(
        timestamp=datetime.now(timezone.utc) - timedelta(minutes=1), service_name="svc", body=body,
        attributes={
            "tags": ["a", "b"], "object": {"z": 1, "a": [True, None], "empty": {}}, "none": [],
            "raw": "AAE=", "n": 0, "f": 1.5, "ok": False, "s": "",
        },
        resource_attributes=resource,
    )])

    [log] = await store.search_logs(tenant, LogQuery())
    assert log.body == body
    assert log.attributes == {
        "tags": '["a","b"]', "object": '{"a":[true,null],"empty":{},"z":1}', "none": "[]",
        "raw": "AAE=", "n": 0, "f": 1.5, "ok": False, "s": "",
    }
    assert log.attributes["ok"] is False
    assert log.resource_attributes == resource
    assert [r.body for r in await store.search_logs(tenant, LogQuery(text="pod"))] == [body]
    assert [r.body for r in await store.search_logs(tenant, LogQuery(text="café"))] == [body]
    assert [r.body for r in await store.search_logs(tenant, LogQuery(text="错误"))] == [body]


async def test_metric_series_buckets_points(store):
    tenant, base = _tenant(), _base()
    await store.write_metric_points(tenant, [
        MetricPoint(service_name="svc", operation_name="a", metric_name="m", timestamp=base + timedelta(seconds=1), value=1.0),
        MetricPoint(service_name="svc", operation_name="b", metric_name="m", timestamp=base + timedelta(seconds=2), value=5.0),
        MetricPoint(service_name="svc", operation_name="a", metric_name="m", timestamp=base + timedelta(minutes=2), value=3.0),
        MetricPoint(service_name="svc", operation_name="a", metric_name="other", timestamp=base, value=99.0),
    ])
    whole = await store.metric_series(tenant, "svc", None, "m", base, base + timedelta(minutes=3), MINUTE)
    assert [(b.start, b.count, b.sum, b.min, b.max) for b in whole] == [
        (base, 2, 6.0, 1.0, 5.0),
        (base + timedelta(minutes=2), 1, 3.0, 3.0, 3.0),
    ]
    only_a = await store.metric_series(tenant, "svc", "a", "m", base, base + timedelta(minutes=3), MINUTE)
    assert [b.sum for b in only_a] == [1.0, 3.0]


async def test_operation_activity_reports_latest_values_by_span_time(store):
    tenant, base = _tenant(), _base()
    await store.write_spans(tenant, [
        _span("svc", "op", base + timedelta(minutes=1), weight=2.0, attributes={
            "agenttel.baseline.latency_p99_ms": 100, "agenttel.topology.team": "old", "http.route": "/x",
        }, resource={"service.version": "1.0", "host.name": "h1"}),
        _span("svc", "op", base + timedelta(minutes=2), attributes={
            "agenttel.topology.team": "payments", "agenttel.deployment.canary": False,
        }, resource={"service.version": "1.1"}),
        _span("svc", "old-op", base - timedelta(hours=1)),
    ])
    activity = await store.operation_activity(tenant, base)

    assert set(activity) == {OperationKey("svc", "op")}
    entry = activity[OperationKey("svc", "op")]
    assert entry.span_count == 3.0
    assert entry.last_seen == base + timedelta(minutes=2)
    assert entry.latest == {
        "agenttel.baseline.latency_p99_ms": 100,
        "agenttel.topology.team": "payments",
        "agenttel.deployment.canary": False,
        "service.version": "1.1",
    }


async def test_operation_activity_leaves_out_keys_the_derive_pass_no_longer_reads(store):
    tenant, base = _tenant(), _base()
    await store.write_spans(tenant, [
        _span("svc", "op", base + timedelta(minutes=1), attributes={
            "agenttel.capacity.utilization": 0.97, "agenttel.baseline.latency_p99_ms": 100,
        }),
    ])
    activity = await store.operation_activity(tenant, base)
    assert activity[OperationKey("svc", "op")].latest == {"agenttel.baseline.latency_p99_ms": 100}


async def test_operation_activity_counts_whole_minutes(store):
    tenant, base = _tenant(), _base()
    await store.write_spans(tenant, [
        _span("svc", "op", base + timedelta(seconds=10)),
        _span("svc", "op", base - timedelta(seconds=10)),  # the minute before: not counted
    ])
    activity = await store.operation_activity(tenant, base + timedelta(seconds=30))
    assert activity[OperationKey("svc", "op")].span_count == 1.0
    assert activity[OperationKey("svc", "op")].last_seen == base + timedelta(seconds=10)


async def test_latest_metric_values_take_the_newest_point_per_metric(store):
    tenant, other, base = _tenant(), _tenant(), _base()
    await store.write_metric_points(tenant, [
        MetricPoint(service_name="svc", operation_name="GET /a", metric_name="m", timestamp=base, value=1.0),
        MetricPoint(service_name="svc", operation_name="GET /a", metric_name="m",
                    timestamp=base + timedelta(minutes=2), value=3.0),
        MetricPoint(service_name="svc", operation_name="GET /a", metric_name="m",
                    timestamp=base + timedelta(minutes=1), value=2.0),  # written last, but older
        MetricPoint(service_name="svc", metric_name="queue_depth", timestamp=base, value=7.0),
        MetricPoint(service_name="svc", metric_name="old", timestamp=base - timedelta(minutes=10), value=9.0),
    ])
    await store.write_metric_points(other, [
        MetricPoint(service_name="svc", operation_name="GET /a", metric_name="m", timestamp=base, value=99.0),
    ])

    assert await store.latest_metric_values(tenant, base - timedelta(seconds=1)) == {
        OperationKey("svc", "GET /a"): {"m": 3.0},
        OperationKey("svc", ""): {"queue_depth": 7.0},
    }
    assert await store.latest_metric_values(_tenant(), base) == {}


# --- k8s metric points ------------------------------------------------------------


def _k8s_point(
    name: str, when: datetime, value: float, *, metric: str = "k8s.container.restarts", kind: str = "container",
    namespace: str = "shop", pod: str = "checkout-1", attributes: dict | None = None, resource: dict | None = None,
    node: str = "node-1", workload: tuple[str, str] = ("deployment", "checkout"), cluster: str = "prod",
) -> K8sMetricPoint:
    return K8sMetricPoint(
        cluster=cluster, namespace=namespace, object_kind=kind, object_name=name, pod=pod, node=node,
        workload_kind=workload[0], workload_name=workload[1], metric_name=metric, attributes=attributes or {},
        resource_attributes=resource or {"k8s.namespace.name": namespace}, timestamp=when, value=value,
    )


def _k8s_series(values: K8sMetricValues) -> list[tuple]:
    return [(v.object_name, v.metric_name, v.attributes) for v in values.values]


async def test_k8s_metric_values_sum_up_each_series_in_a_range(store):
    tenant, base = _tenant(), _base()
    restarts = [(0, 2.0), (5, 3.0), (10, 3.0), (2, 2.0)]  # minutes after base, written out of order
    await store.write_k8s_metric_points(tenant, [
        *[_k8s_point("app", base + timedelta(minutes=m), v, resource={"container.id": f"c{m}"}) for m, v in restarts],
        _k8s_point("checkout-1", base + timedelta(minutes=1), 2.0, metric="k8s.pod.phase", kind="pod",
                   node="node-2", workload=("replicaset", "checkout-7d9f"), resource={"k8s.pod.uid": "u1"}),
    ])
    found = await store.k8s_metric_values(tenant, K8sMetricQuery(start=base, end=base + HOUR))

    assert not found.capped
    app, pod = found.values
    assert (app.cluster, app.namespace, app.object_kind, app.object_name, app.pod, app.metric_name) == (
        "prod", "shop", "container", "app", "checkout-1", "k8s.container.restarts",
    )
    assert app.attributes == {}
    # A container.id that changed on a restart doesn't make a new series: the resource is the last point's.
    assert (app.count, app.first_value, app.last_value, app.min, app.max) == (4, 2.0, 3.0, 2.0, 3.0)
    assert (app.first_at, app.last_at) == (base, base + timedelta(minutes=10))
    assert (app.node, app.workload_kind, app.workload_name, app.resource_attributes) == (
        "node-1", "deployment", "checkout", {"container.id": "c10"},
    )
    assert (pod.object_kind, pod.metric_name, pod.count, pod.first_value, pod.last_value) == (
        "pod", "k8s.pod.phase", 1, 2.0, 2.0,
    )
    assert (pod.node, pod.workload_kind, pod.workload_name, pod.resource_attributes) == (
        "node-2", "replicaset", "checkout-7d9f", {"k8s.pod.uid": "u1"},
    )
    assert pod.first_at == pod.last_at == base + timedelta(minutes=1)


async def test_a_points_own_attributes_split_its_series(store):
    tenant, base = _tenant(), _base()
    io = "k8s.pod.network.io"
    await store.write_k8s_metric_points(tenant, [
        _k8s_point("checkout-1", base, 10.0, metric=io, kind="pod", attributes={"interface": "eth0", "direction": "receive"}),
        _k8s_point("checkout-1", base + MINUTE, 20.0, metric=io, kind="pod",
                   attributes={"direction": "receive", "interface": "eth0"}),
        _k8s_point("checkout-1", base, 5.0, metric=io, kind="pod", attributes={"interface": "eth0", "direction": "transmit"}),
        _k8s_point("checkout-1", base, 1.0, metric=io, kind="pod", attributes={"interface": "eth0", "flags": 2.0}),
    ])
    found = await store.k8s_metric_values(tenant, K8sMetricQuery(start=base, end=base + HOUR))
    # Ordered by the attributes' stored text: compact JSON with sorted keys.
    assert [(v.attributes, v.count, v.last_value) for v in found.values] == [
        ({"direction": "receive", "interface": "eth0"}, 2, 20.0),
        ({"direction": "transmit", "interface": "eth0"}, 1, 5.0),
        ({"flags": 2, "interface": "eth0"}, 1, 1.0),
    ]


async def test_k8s_metric_values_read_start_to_end_and_the_last_hour_by_default(store):
    tenant, now = _tenant(), datetime.now(timezone.utc)
    start, end = floor_to(now, MINUTE) - 2 * HOUR, floor_to(now, MINUTE) - HOUR
    await store.write_k8s_metric_points(tenant, [
        _k8s_point("before", start - timedelta(microseconds=1), 1.0),
        _k8s_point("at-start", start, 1.0),
        _k8s_point("before-end", end - timedelta(microseconds=1), 1.0),
        _k8s_point("at-end", end, 1.0),
        _k8s_point("recent", now - timedelta(minutes=30), 1.0),
    ])
    window = await store.k8s_metric_values(tenant, K8sMetricQuery(start=start, end=end), now=now)
    assert [v.object_name for v in window.values] == ["at-start", "before-end"]
    recent = await store.k8s_metric_values(tenant, K8sMetricQuery(), now=now)
    assert [v.object_name for v in recent.values] == ["recent"]
    with pytest.raises(TelemetryRequestError):
        await store.k8s_metric_values(tenant, K8sMetricQuery(start=now - timedelta(days=8), end=now), now=now)
    with pytest.raises(TelemetryRequestError):
        await store.k8s_metric_values(tenant, K8sMetricQuery(start=end, end=start), now=now)


async def test_k8s_metric_values_filter_on_namespace_kind_workload_and_metric(store):
    tenant, base = _tenant(), _base()
    await store.write_k8s_metric_points(tenant, [
        _k8s_point("app", base, 1.0),
        _k8s_point("app", base, 1.0, metric="k8s.container.ready"),
        _k8s_point("checkout-1", base, 2.0, metric="k8s.pod.phase", kind="pod"),
        _k8s_point("db", base, 1.0, namespace="data", workload=("statefulset", "db")),
        _k8s_point("worker", base, 1.0, workload=("deployment", "worker")),
        _k8s_point("node-1", base, 1.0, metric="k8s.node.condition", kind="node", namespace="", pod="", workload=("", "")),
    ])

    async def names(**filters) -> list[tuple[str, str]]:
        found = await store.k8s_metric_values(tenant, K8sMetricQuery(start=base, end=base + HOUR, **filters))
        return [(v.object_name, v.metric_name) for v in found.values]

    assert len(await names()) == 6
    assert await names(namespace="data") == [("db", "k8s.container.restarts")]
    assert await names(namespace="") == [("node-1", "k8s.node.condition")]
    assert await names(object_kind="pod") == [("checkout-1", "k8s.pod.phase")]
    assert await names(workload_kind="deployment", workload_name="worker") == [("worker", "k8s.container.restarts")]
    assert await names(workload_kind="deployment", workload_name="checkout", object_kind="container") == [
        ("app", "k8s.container.ready"), ("app", "k8s.container.restarts"),
    ]
    assert await names(metric_names=["k8s.pod.phase", "k8s.container.ready"]) == [
        ("app", "k8s.container.ready"), ("checkout-1", "k8s.pod.phase"),
    ]
    assert len(await names(metric_names=[])) == 6  # an empty list names no filter
    assert await names(namespace="shop", object_kind="node") == []
    with pytest.raises(ValueError):
        K8sMetricQuery(workload_kind="deployment")


async def test_points_at_one_time_give_the_lowest_first_and_the_highest_last(store):
    tenant, base = _tenant(), _base()
    await store.write_k8s_metric_points(tenant, [
        _k8s_point("app", base, 5.0, node="n-a"),
        _k8s_point("app", base, 1.0, node="n-b"),
        _k8s_point("app", base + MINUTE, 4.0, node="n-c"),
        _k8s_point("app", base + MINUTE, 9.0, node="n-d"),
        _k8s_point("app", base + MINUTE, 7.0, node="n-e"),
    ])
    [app] = (await store.k8s_metric_values(tenant, K8sMetricQuery(start=base, end=base + HOUR))).values
    assert (app.first_value, app.last_value, app.min, app.max, app.count) == (1.0, 9.0, 1.0, 9.0, 5)
    assert app.node == "n-d"  # the last point's


async def test_k8s_series_come_in_byte_order_up_to_the_limit(store):
    tenant, base = _tenant(), _base()
    await store.write_k8s_metric_points(tenant, [
        _k8s_point("b", base, 1.0),
        _k8s_point("a", base, 1.0, metric="m2"),
        _k8s_point("a", base, 1.0, metric="m1"),
        _k8s_point("B", base, 1.0),  # upper case before lower in byte order, whatever a locale says
        _k8s_point("a", base, 1.0, namespace="data"),
        _k8s_point("z", base, 1.0, cluster="dev"),
    ])
    query = {"start": base, "end": base + HOUR}
    whole = await store.k8s_metric_values(tenant, K8sMetricQuery(**query))
    assert [(v.cluster, v.namespace, v.object_name, v.metric_name) for v in whole.values] == [
        ("dev", "shop", "z", "k8s.container.restarts"),
        ("prod", "data", "a", "k8s.container.restarts"),
        ("prod", "shop", "B", "k8s.container.restarts"),
        ("prod", "shop", "a", "m1"),
        ("prod", "shop", "a", "m2"),
        ("prod", "shop", "b", "k8s.container.restarts"),
    ]
    assert not whole.capped
    two = await store.k8s_metric_values(tenant, K8sMetricQuery(**query, limit=2))
    assert two.capped and two.values == whole.values[:2]
    six = await store.k8s_metric_values(tenant, K8sMetricQuery(**query, limit=6))
    assert not six.capped and six.values == whole.values


async def test_a_k8s_batch_resent_with_its_token_is_stored_once(store):
    tenant, base = _tenant(), _base()
    points = [_k8s_point("app", base + timedelta(seconds=i), float(i)) for i in range(3)]
    await store.write_k8s_metric_points(tenant, points, dedup_token="k8s-1")
    await store.write_k8s_metric_points(tenant, points, dedup_token="k8s-1")
    await store.write_k8s_metric_points(tenant, points[:1], dedup_token="k8s-2")  # another batch: stored
    [app] = (await store.k8s_metric_values(tenant, K8sMetricQuery(start=base, end=base + HOUR))).values
    assert app.count == 4


async def test_k8s_metric_points_stay_with_their_tenant(store):
    tenant, other, base = _tenant(), _tenant(), _base()
    await store.write_k8s_metric_points(tenant, [_k8s_point("app", base, 1.0)])
    query = K8sMetricQuery(start=base, end=base + HOUR)
    assert len((await store.k8s_metric_values(tenant, query)).values) == 1
    assert (await store.k8s_metric_values(other, query)).values == []


async def test_raw_retention_removes_k8s_metric_points(store):
    tenant, now = _tenant(), datetime.now(timezone.utc)
    old, fresh = now - timedelta(days=8), now - HOUR
    await store.write_k8s_metric_points(tenant, [_k8s_point("old", old, 1.0), _k8s_point("fresh", fresh, 1.0)])
    await store.apply_retention(RetentionSettings(raw_days=7))

    week = await store.k8s_metric_values(tenant, K8sMetricQuery(start=now - timedelta(days=7), end=now), now=now)
    assert [v.object_name for v in week.values] == ["fresh"]
    around_old = K8sMetricQuery(start=old - HOUR, end=old + HOUR)
    assert (await store.k8s_metric_values(tenant, around_old, now=now)).values == []


async def test_k8s_metric_queries_over_the_limits_are_refused(store):
    tenant, base = _tenant(), _base()
    for query in (
        K8sMetricQuery(start=base, end=base + HOUR, limit=0),
        K8sMetricQuery(start=base, end=base + HOUR, limit=MAX_K8S_SERIES + 1),
        K8sMetricQuery(start=base, end=base + HOUR, metric_names=[f"m{i}" for i in range(MAX_K8S_METRIC_NAMES + 1)]),
    ):
        with pytest.raises(TelemetryRequestError):
            await store.k8s_metric_values(tenant, query)
    names = [f"m{i}" for i in range(MAX_K8S_METRIC_NAMES)]
    found = await store.k8s_metric_values(tenant, K8sMetricQuery(start=base, end=base + HOUR, metric_names=names,
                                                                 limit=MAX_K8S_SERIES))
    assert found.values == [] and not found.capped


# --- k8s events ---------------------------------------------------------------------


def _k8s_event(
    uid: str, when: datetime, *, count: int = 1, reason: str = "BackOff", kind: str = "Warning",
    namespace: str = "shop", object_kind: str = "pod", object_name: str = "checkout-1", cluster: str = "prod",
) -> K8sEvent:
    return K8sEvent(
        uid=uid, cluster=cluster, namespace=namespace, object_kind=object_kind, object_name=object_name,
        reason=reason, type=kind, count=count, seen_at=when,
    )


async def test_k8s_events_round_trip(store):
    tenant, base = _tenant(), _base()
    written = _k8s_event("u1", base + timedelta(seconds=1, microseconds=250), count=3)
    await store.write_k8s_events(tenant, [written])
    assert await store.k8s_events(tenant, K8sEventQuery(start=base, end=base + HOUR)) == [written]


async def test_k8s_event_counts_from_1_to_the_most_an_int32_holds_round_trip(store):
    tenant, base = _tenant(), _base()
    written = [_k8s_event("most", base, count=MAX_K8S_EVENT_COUNT), _k8s_event("least", base, count=1)]
    await store.write_k8s_events(tenant, written)
    found = await store.k8s_events(tenant, K8sEventQuery(start=base, end=base + HOUR))
    assert {e.uid: e.count for e in found} == {"most": 2**31 - 1, "least": 1}
    for count in (0, 2**31):
        with pytest.raises(ValueError):
            _k8s_event("over", base, count=count)


async def test_an_events_observations_read_as_its_newest(store):
    tenant, base = _tenant(), _base()
    await store.write_k8s_events(tenant, [
        _k8s_event("u1", base, count=1, reason="first"),
        _k8s_event("u1", base + MINUTE, count=4, reason="newest"),
        _k8s_event("u1", base + timedelta(seconds=30), count=2, reason="between"),
        _k8s_event("u2", base + MINUTE, count=2, reason="lower count"),
        _k8s_event("u2", base + MINUTE, count=5, reason="higher count"),
        _k8s_event("u1", base, count=1, cluster="dev", reason="another cluster's"),
    ])
    found = await store.k8s_events(tenant, K8sEventQuery(start=base, end=base + HOUR))
    # Newest first; at one time, the higher uid first.
    assert [(e.cluster, e.uid, e.count, e.reason, e.seen_at) for e in found] == [
        ("prod", "u2", 5, "higher count", base + MINUTE),
        ("prod", "u1", 4, "newest", base + MINUTE),
        ("dev", "u1", 1, "another cluster's", base),
    ]


@pytest.mark.parametrize("field, low, high", [
    ("kind", "Normal", "Warning"), ("reason", "BackOff", "Unhealthy"), ("reason", "B", "a"),
    ("namespace", "data", "shop"), ("object_kind", "deployment", "pod"), ("object_name", "Z", "z"),
    ("reason", "a", "\u00e9"), ("reason", "\uffff", "\U0001f600"),  # byte order, not UTF-16's
])
async def test_of_two_k8s_event_observations_at_one_time_and_count_every_store_returns_one(store, field, low, high):
    tenant, base = _tenant(), _base()
    await store.write_k8s_events(tenant, [
        _k8s_event("high-first", base, count=2, **{field: high}),
        _k8s_event("high-first", base, count=2, **{field: low}),
        _k8s_event("low-first", base, count=2, **{field: low}),
        _k8s_event("low-first", base, count=2, **{field: high}),
    ])
    found = await store.k8s_events(tenant, K8sEventQuery(start=base, end=base + HOUR))
    attribute = "type" if field == "kind" else field
    assert [(e.uid, getattr(e, attribute)) for e in found] == [("low-first", high), ("high-first", high)]


async def test_k8s_events_come_newest_first_then_by_uid_in_byte_order(store):
    tenant, base = _tenant(), _base()
    await store.write_k8s_events(tenant, [
        _k8s_event("a", base),
        _k8s_event("B", base),  # upper case before lower in byte order, whatever a locale says
        _k8s_event("b", base),
        _k8s_event("c", base - MINUTE),
        _k8s_event("z", base + MINUTE),
    ])
    found = await store.k8s_events(tenant, K8sEventQuery(start=base - HOUR, end=base + HOUR))
    assert [e.uid for e in found] == ["z", "b", "a", "B", "c"]
    two = await store.k8s_events(tenant, K8sEventQuery(start=base - HOUR, end=base + HOUR, limit=2))
    assert two == found[:2]


async def test_k8s_events_read_start_to_end_and_the_last_hour_by_default(store):
    tenant, now = _tenant(), datetime.now(timezone.utc)
    start, end = floor_to(now, MINUTE) - 2 * HOUR, floor_to(now, MINUTE) - HOUR
    await store.write_k8s_events(tenant, [
        _k8s_event("before", start - timedelta(microseconds=1)),
        _k8s_event("at-start", start),
        _k8s_event("before-end", end - timedelta(microseconds=1)),
        _k8s_event("at-end", end),
        _k8s_event("recent", now - timedelta(minutes=30)),
    ])
    window = await store.k8s_events(tenant, K8sEventQuery(start=start, end=end), now=now)
    assert [e.uid for e in window] == ["before-end", "at-start"]
    assert [e.uid for e in await store.k8s_events(tenant, K8sEventQuery(), now=now)] == ["recent"]
    with pytest.raises(TelemetryRequestError):
        await store.k8s_events(tenant, K8sEventQuery(start=now - timedelta(days=8), end=now), now=now)
    with pytest.raises(TelemetryRequestError):
        await store.k8s_events(tenant, K8sEventQuery(start=end, end=start), now=now)


async def test_k8s_events_filter_each_observation(store):
    tenant, base = _tenant(), _base()
    await store.write_k8s_events(tenant, [
        _k8s_event("backoff", base),
        _k8s_event("pulled", base, reason="Pulled", kind="Normal"),
        _k8s_event("scaled", base, reason="ScalingReplicaSet", kind="Normal", object_kind="deployment",
                   object_name="checkout"),
        _k8s_event("data", base, namespace="data", object_name="db-0"),
        _k8s_event("node", base, reason="NodeNotReady", namespace="", object_kind="node", object_name="node-1"),
        # An event that was a warning and is now normal: only its observations that match count.
        _k8s_event("changed", base, reason="Unhealthy"),
        _k8s_event("changed", base + MINUTE, reason="Unhealthy", kind="Normal", count=2),
    ])

    async def uids(**filters) -> list[str]:
        found = await store.k8s_events(tenant, K8sEventQuery(start=base, end=base + HOUR, **filters))
        return sorted(e.uid for e in found)

    assert len(await uids()) == 6
    assert await uids(namespace="data") == ["data"]
    assert await uids(namespace="") == ["node"]
    assert await uids(object_kind="deployment") == ["scaled"]
    assert await uids(object_kind="pod", object_name="db-0") == ["data"]
    assert await uids(object_kind="node", object_name="checkout-1") == []
    assert await uids(reasons=["Pulled", "NodeNotReady"]) == ["node", "pulled"]
    assert len(await uids(reasons=[])) == 6  # an empty list names no filter
    assert await uids(warnings_only=True) == ["backoff", "changed", "data", "node"]
    [changed] = await store.k8s_events(
        tenant, K8sEventQuery(start=base, end=base + HOUR, warnings_only=True, object_kind="pod", reasons=["Unhealthy"]),
    )
    assert (changed.type, changed.count, changed.seen_at) == ("Warning", 1, base)
    with pytest.raises(ValueError):
        K8sEventQuery(object_name="checkout-1")


async def test_a_k8s_event_batch_resent_with_its_token_is_stored_once(store):
    tenant, base = _tenant(), _base()
    events = [_k8s_event(f"u{i}", base + timedelta(seconds=i)) for i in range(3)]
    await store.write_k8s_events(tenant, events, dedup_token="events-1")
    await store.write_k8s_events(tenant, events, dedup_token="events-1")
    # Another batch is stored: the same event seen again, later, by its count.
    await store.write_k8s_events(tenant, [_k8s_event("u0", base + MINUTE, count=2)], dedup_token="events-2")
    found = await store.k8s_events(tenant, K8sEventQuery(start=base, end=base + HOUR))
    assert [(e.uid, e.count) for e in found] == [("u0", 2), ("u2", 1), ("u1", 1)]
    # The same batch under another table's token is still stored: tokens are per signal.
    other = _tenant()
    await store.write_k8s_metric_points(other, [_k8s_point("app", base, 1.0)], dedup_token="shared")
    await store.write_k8s_events(other, events[:1], dedup_token="shared")
    assert len(await store.k8s_events(other, K8sEventQuery(start=base, end=base + HOUR))) == 1


async def test_k8s_events_stay_with_their_tenant(store):
    tenant, other, base = _tenant(), _tenant(), _base()
    await store.write_k8s_events(tenant, [_k8s_event("u1", base)])
    query = K8sEventQuery(start=base, end=base + HOUR)
    assert len(await store.k8s_events(tenant, query)) == 1
    assert await store.k8s_events(other, query) == []


async def test_log_retention_removes_k8s_events(store):
    tenant, now = _tenant(), datetime.now(timezone.utc)
    old, fresh = now - timedelta(days=8), now - HOUR
    await store.write_k8s_events(tenant, [_k8s_event("old", old), _k8s_event("fresh", fresh)])
    await store.apply_retention(RetentionSettings(log_days=7))

    week = await store.k8s_events(tenant, K8sEventQuery(start=now - timedelta(days=7), end=now), now=now)
    assert [e.uid for e in week] == ["fresh"]
    assert await store.k8s_events(tenant, K8sEventQuery(start=old - HOUR, end=old + HOUR), now=now) == []


async def test_k8s_event_queries_over_the_limits_are_refused(store):
    tenant, base = _tenant(), _base()
    for query in (
        K8sEventQuery(start=base, end=base + HOUR, limit=0),
        K8sEventQuery(start=base, end=base + HOUR, limit=MAX_K8S_EVENTS + 1),
        K8sEventQuery(start=base, end=base + HOUR, reasons=[f"r{i}" for i in range(MAX_K8S_EVENT_REASONS + 1)]),
    ):
        with pytest.raises(TelemetryRequestError):
            await store.k8s_events(tenant, query)
    reasons = [f"r{i}" for i in range(MAX_K8S_EVENT_REASONS)]
    query = K8sEventQuery(start=base, end=base + HOUR, reasons=reasons, limit=MAX_K8S_EVENTS)
    assert await store.k8s_events(tenant, query) == []


# --- service workloads --------------------------------------------------------------


def _pod(namespace: str = "shop", cluster: str = "prod", **names: str) -> dict:
    """A span's resource as the k8sattributes processor sets it: k8s.<kind>.name for each of ``names``."""
    resource = {"k8s.cluster.name": cluster, "k8s.namespace.name": namespace}
    resource["k8s.pod.name"] = f"pod-{uuid.uuid4().hex[:6]}"
    resource.update({f"k8s.{kind}.name": name for kind, name in names.items()})
    return resource


def _workloads(found) -> list[tuple]:
    return [(w.service_name, w.cluster, w.namespace, w.workload_kind, w.workload_name) for w in found]


async def test_service_workloads_name_where_each_services_spans_came_from(store):
    tenant, base = _tenant(), _base()
    await store.write_spans(tenant, [
        # The owner is the workload: a Deployment's pods name their ReplicaSet too; a CronJob's its Job.
        _span("checkout", "GET /cart", base, resource=_pod(deployment="checkout", replicaset="checkout-7d9f")),
        _span("checkout", "GET /cart", base + MINUTE, resource=_pod(deployment="checkout", replicaset="checkout-5c2a")),
        _span("report", "run", base, resource=_pod(namespace="jobs", job="report-2911", cronjob="report")),
        # Two services in one workload.
        _span("api", "GET /", base, resource=_pod(deployment="api")),
        _span("api-admin", "GET /admin", base, resource=_pod(deployment="api")),
        # A namespace and no workload; a workload whose owner's name is empty.
        _span("cache", "get", base, resource=_pod()),
        _span("legacy", "get", base, resource=_pod(deployment="", replicaset="legacy-1")),
        # A service in two places is two rows.
        _span("search", "q", base, resource=_pod(statefulset="search")),
        _span("search", "q", base, resource=_pod(namespace="search-next", daemonset="search")),
        # No namespace and no workload: none.
        _span("plain", "op", base),
        _span("bare", "op", base, resource={"k8s.pod.name": "bare-1", "k8s.cluster.name": "prod"}),
        _span("empty", "op", base, resource={"k8s.namespace.name": "", "k8s.deployment.name": ""}),
    ])
    found = await store.service_workloads(tenant, base - HOUR)

    assert _workloads(found) == [
        ("api", "prod", "shop", "deployment", "api"),
        ("api-admin", "prod", "shop", "deployment", "api"),
        ("cache", "prod", "shop", "", ""),
        ("checkout", "prod", "shop", "deployment", "checkout"),
        ("legacy", "prod", "shop", "replicaset", "legacy-1"),
        ("report", "prod", "jobs", "cronjob", "report"),
        ("search", "prod", "search-next", "daemonset", "search"),
        ("search", "prod", "shop", "statefulset", "search"),
    ]
    assert {w.service_name: w.last_seen for w in found}["checkout"] == base + MINUTE


async def test_service_workloads_read_from_since(store):
    tenant, base = _tenant(), _base()
    await store.write_spans(tenant, [
        _span("checkout", "op", base, resource=_pod(deployment="checkout")),
        _span("checkout", "op", base + 10 * MINUTE, resource=_pod(deployment="checkout")),
        _span("checkout", "op", base + 2 * MINUTE, resource=_pod(deployment="checkout-old")),
    ])
    since = base + 10 * MINUTE
    found = await store.service_workloads(tenant, since)
    assert _workloads(found) == [("checkout", "prod", "shop", "deployment", "checkout")]
    assert found[0].last_seen == since  # since is in, and the newest span's end is the one returned
    assert await store.service_workloads(tenant, since + timedelta(microseconds=1)) == []
    earlier = await store.service_workloads(tenant, base)
    assert [(w.workload_name, w.last_seen) for w in earlier] == [
        ("checkout", base + 10 * MINUTE), ("checkout-old", base + 2 * MINUTE),
    ]


async def test_service_workloads_reach_back_7_days_at_most(store):
    tenant, now = _tenant(), datetime.now(timezone.utc)
    assert await store.service_workloads(tenant, now - timedelta(days=7), now=now) == []
    with pytest.raises(TelemetryRequestError):
        await store.service_workloads(tenant, now - timedelta(days=7, seconds=1), now=now)


async def test_service_workloads_stay_with_their_tenant(store):
    tenant, other, base = _tenant(), _tenant(), _base()
    await store.write_spans(tenant, [_span("checkout", "op", base, resource=_pod(deployment="checkout"))])
    assert len(await store.service_workloads(tenant, base - HOUR)) == 1
    assert await store.service_workloads(other, base - HOUR) == []


async def test_raw_retention_removes_service_workloads(store):
    tenant, now = _tenant(), datetime.now(timezone.utc)
    await store.write_spans(tenant, [
        _span("checkout", "op", now - timedelta(days=2), resource=_pod(deployment="checkout-old")),
        _span("checkout", "op", now - HOUR, resource=_pod(deployment="checkout")),
    ])
    await store.apply_retention(RetentionSettings(raw_days=1))
    found = await store.service_workloads(tenant, now - timedelta(days=3), now=now)
    assert [w.workload_name for w in found] == ["checkout"]


async def test_service_workloads_never_read_past_the_raw_retention_horizon(store):
    """Memory and ClickHouse after a pass keeping 1 day; Postgres built with ``retention_days=1``, as production
    builds it, with nothing deleted yet."""
    if isinstance(store, PostgresTelemetryStore):
        store = PostgresTelemetryStore(store._storage, build_index=False, retention_days=1)
    else:
        await store.apply_retention(RetentionSettings(raw_days=1))
    tenant, now = _tenant(), datetime.now(timezone.utc)
    await store.write_spans(tenant, [
        _span("checkout", "op", now - timedelta(days=2), resource=_pod(deployment="checkout-old")),
        _span("checkout", "op", now - HOUR, resource=_pod(deployment="checkout")),
    ])
    found = await store.service_workloads(tenant, now - timedelta(days=3), now=now)
    assert [w.workload_name for w in found] == ["checkout"]


# --- a service's k8s metric points ----------------------------------------------------


def _service_k8s_point(service: str, when: datetime, value: float, *, metric: str = "m") -> K8sMetricPoint:
    """A container's k8s point whose resource named ``service`` (``""``: none)."""
    return K8sMetricPoint(
        object_kind="container", object_name="app", pod="checkout-1", metric_name=metric, service_name=service,
        resource_attributes={"service.name": service} if service else {}, timestamp=when, value=value,
    )


def _as_rows(buckets) -> list[tuple]:
    return [(b.start, b.count, b.sum, b.min, b.max) for b in buckets]


async def test_metric_series_counts_a_services_k8s_points_with_its_own(store):
    """A service's k8s points are among its metric points under operation "": the whole service and "" read them,
    merged per bucket with its own; one of its operations doesn't. Another service's, a point naming none, and
    another tenant's are left out."""
    tenant, other, base = _tenant(), _tenant(), _base()
    await store.write_metric_points(tenant, [
        MetricPoint(service_name="svc", operation_name="op", metric_name="m", timestamp=base + timedelta(seconds=1), value=1.0),
        MetricPoint(service_name="svc", metric_name="m", timestamp=base + timedelta(seconds=2), value=2.0),
    ])
    await store.write_k8s_metric_points(tenant, [
        _service_k8s_point("svc", base + timedelta(seconds=3), 4.0),
        _service_k8s_point("svc", base + timedelta(minutes=2), 8.0),
        _service_k8s_point("svc", base + timedelta(seconds=4), 50.0, metric="n"),
        _service_k8s_point("", base + timedelta(seconds=5), 100.0),
        _service_k8s_point("other", base + timedelta(seconds=6), 200.0),
    ])
    await store.write_k8s_metric_points(other, [_service_k8s_point("svc", base + timedelta(seconds=7), 300.0)])
    end = base + timedelta(minutes=3)

    assert _as_rows(await store.metric_series(tenant, "svc", None, "m", base, end, MINUTE)) == [
        (base, 3, 7.0, 1.0, 4.0), (base + timedelta(minutes=2), 1, 8.0, 8.0, 8.0),
    ]
    assert _as_rows(await store.metric_series(tenant, "svc", "", "m", base, end, MINUTE)) == [
        (base, 2, 6.0, 2.0, 4.0), (base + timedelta(minutes=2), 1, 8.0, 8.0, 8.0),
    ]
    assert _as_rows(await store.metric_series(tenant, "svc", "op", "m", base, end, MINUTE)) == [(base, 1, 1.0, 1.0, 1.0)]
    assert _as_rows(await store.metric_series(tenant, "other", None, "m", base, end, MINUTE)) == [
        (base, 1, 200.0, 200.0, 200.0),
    ]
    assert await store.metric_series(tenant, "", None, "m", base, end, MINUTE) == []
    assert _as_rows(await store.metric_series(other, "svc", None, "m", base, end, MINUTE)) == [
        (base, 1, 300.0, 300.0, 300.0),
    ]


async def test_latest_metric_values_take_a_services_newest_k8s_point(store):
    """(svc, "") holds each metric's newest value, whichever table holds it; a k8s point naming no service gives no
    key, and another tenant's none."""
    tenant, other, base = _tenant(), _tenant(), _base()
    await store.write_metric_points(tenant, [
        MetricPoint(service_name="svc", metric_name="m", timestamp=base + timedelta(minutes=1), value=1.0),
        MetricPoint(service_name="svc", metric_name="n", timestamp=base + timedelta(minutes=2), value=5.0),
        MetricPoint(service_name="svc", operation_name="op", metric_name="m", timestamp=base, value=9.0),
    ])
    await store.write_k8s_metric_points(tenant, [
        _service_k8s_point("svc", base + timedelta(minutes=2), 2.0),
        _service_k8s_point("svc", base, 3.0),  # older than the service's own
        _service_k8s_point("svc", base + timedelta(minutes=1), 4.0, metric="n"),  # older than the service's own
        _service_k8s_point("svc", base, 6.0, metric="k"),
        _service_k8s_point("", base + timedelta(minutes=3), 7.0),
    ])
    await store.write_k8s_metric_points(other, [_service_k8s_point("svc", base + timedelta(minutes=3), 8.0)])

    assert await store.latest_metric_values(tenant, base - timedelta(seconds=1)) == {
        OperationKey("svc", ""): {"m": 2.0, "n": 5.0, "k": 6.0},
        OperationKey("svc", "op"): {"m": 9.0},
    }
    assert await store.latest_metric_values(other, base - timedelta(seconds=1)) == {OperationKey("svc", ""): {"m": 8.0}}


async def test_a_services_hourly_metric_series_counts_its_k8s_points(store):
    """Points 8 days back, read over a range that plans hours: both kinds counted per hour (ClickHouse reads its
    hourly rollup, which a view fills from the k8s points)."""
    tenant, now = _tenant(), datetime.now(timezone.utc)
    hour = floor_to(now - timedelta(days=8), HOUR)
    await store.write_metric_points(tenant, [
        MetricPoint(service_name="svc", metric_name="m", timestamp=hour + timedelta(minutes=5), value=1.0),
        MetricPoint(service_name="svc", metric_name="m", timestamp=hour + timedelta(minutes=70), value=16.0),
    ])
    await store.write_k8s_metric_points(tenant, [
        _service_k8s_point("svc", hour + timedelta(minutes=10), 2.0),
        _service_k8s_point("svc", hour + timedelta(minutes=50), 4.0),
        _service_k8s_point("svc", hour + timedelta(minutes=130), 8.0),
        _service_k8s_point("", hour + timedelta(minutes=15), 100.0),
    ])

    for operation in (None, ""):
        buckets = await store.metric_series(tenant, "svc", operation, "m", now - timedelta(days=10), now, HOUR, now=now)
        assert _as_rows(buckets) == [
            (hour, 3, 7.0, 1.0, 4.0),
            (hour + HOUR, 1, 16.0, 16.0, 16.0),
            (hour + 2 * HOUR, 1, 8.0, 8.0, 8.0),
        ], operation
    assert await store.metric_series(tenant, "svc", "op", "m", now - timedelta(days=10), now, HOUR, now=now) == []


async def test_k8s_metric_values_give_each_series_total(store):
    """Each series' sum is its points' sum in [start, end): a counter stored as its increases gives how much it grew
    in the range. A point just before the start and one at the end are left out."""
    tenant, base = _tenant(), _base()
    end = base + timedelta(minutes=10)
    await store.write_k8s_metric_points(tenant, [
        _k8s_point("app", base - timedelta(microseconds=1), 100.0),
        _k8s_point("app", base, 1.5),
        _k8s_point("app", base + timedelta(minutes=4), 2.0),
        _k8s_point("app", base + timedelta(minutes=9), 0.5),
        _k8s_point("app", end, 100.0),
        _k8s_point("checkout-1", base + timedelta(minutes=1), 3.0, metric="k8s.pod.cpu.time", kind="pod"),
        _k8s_point("checkout-1", base + timedelta(minutes=2), 3.0, metric="k8s.pod.cpu.time", kind="pod"),
    ])
    found = await store.k8s_metric_values(tenant, K8sMetricQuery(start=base, end=end))
    assert [(v.object_name, v.count, v.model_dump().get("sum")) for v in found.values] == [
        ("app", 3, 4.0), ("checkout-1", 2, 6.0),
    ]


# --- a k8s workload's pods, events and series, and a span's cluster ----------------------------------------------

# Names as Kubernetes makes them: a ReplicaSet is its Deployment's name and a pod-template-hash, a pod its
# ReplicaSet's name and 5 generated characters (telemetry_store/k8s.py).
_RS = "checkout-98d569fc7"
_POD = "checkout-98d569fc7-bcgnq"
_POD_B = "checkout-98d569fc7-dfhjk"
_GONE_POD = "checkout-98d569fc7-zx2q4"  # seen only in events
_NEW_RS = "checkout-7b5d4c8f9"
_V2_RS = "checkout-v2-98d569fc7"
_CHECKOUT = ("deployment", "checkout")


def _pod_point(
    pod: str, when: datetime, *, replicaset: str = "", owner: tuple[str, str] | None = None, uid: str | None = None,
    node: str = "node-1", cluster: str = "prod", namespace: str = "shop", container: str = "",
    metric: str | None = None, value: float = 1.0, cluster_uid: str = "",
) -> K8sMetricPoint:
    """A pod's point (a container's, with ``container``), its resource as the k8sattributes processor names it: the
    pod, its uid and node, its ReplicaSet and, with ``owner``, the workload that owns it."""
    resource = {
        "k8s.cluster.name": cluster, "k8s.namespace.name": namespace, "k8s.pod.name": pod,
        "k8s.pod.uid": f"uid-{pod}" if uid is None else uid, "k8s.node.name": node,
    }
    if cluster_uid:
        resource["k8s.cluster.uid"] = cluster_uid
    if replicaset:
        resource["k8s.replicaset.name"] = replicaset
    if owner:
        resource[f"k8s.{owner[0]}.name"] = owner[1]
    if container:
        resource["k8s.container.name"] = container
    workload = owner or (("replicaset", replicaset) if replicaset else ("", ""))
    kind, name = ("container", container) if container else ("pod", pod)
    return K8sMetricPoint(
        cluster=cluster, namespace=namespace, object_kind=kind, object_name=name, pod=pod, node=node,
        workload_kind=workload[0], workload_name=workload[1], metric_name=metric or f"k8s.{kind}.ready",
        resource_attributes=resource, timestamp=when, value=value,
    )


def _object_point(
    kind: str, name: str, when: datetime, *, cluster: str = "prod", namespace: str = "shop", metric: str | None = None,
    value: float = 1.0, owner: tuple[str, str] | None = None,
) -> K8sMetricPoint:
    """A workload's own point, as the k8s_cluster receiver sends a Deployment's or a ReplicaSet's: its name, uid and
    namespace, and the cluster's name; with ``owner``, a resource that names an owner too."""
    resource = {
        "k8s.cluster.name": cluster, "k8s.namespace.name": namespace, f"k8s.{kind}.name": name,
        f"k8s.{kind}.uid": f"uid-{name}",
    }
    if owner:
        resource[f"k8s.{owner[0]}.name"] = owner[1]
    workload = owner or (kind, name)
    return K8sMetricPoint(
        cluster=cluster, namespace=namespace, object_kind=kind, object_name=name, workload_kind=workload[0],
        workload_name=workload[1], metric_name=metric or f"k8s.{kind}.desired", resource_attributes=resource,
        timestamp=when, value=value,
    )


async def test_k8s_pod_workloads_give_each_pods_workload_replicaset_and_uid(store):
    tenant, base = _tenant(), _base()
    await store.write_k8s_metric_points(tenant, [
        _pod_point(_POD, base, replicaset=_RS, owner=_CHECKOUT),
        _pod_point(_POD, base + MINUTE, replicaset=_RS, owner=_CHECKOUT, container="app"),
        _pod_point(_POD, base + 5 * MINUTE, replicaset=_RS, owner=_CHECKOUT, node="node-2"),  # it moved
        # Two points at one time: the greatest workload, ReplicaSet, uid and node, in that order.
        _pod_point(_POD_B, base + 2 * MINUTE, replicaset=_RS, owner=_CHECKOUT, node="node-b"),
        _pod_point(_POD_B, base + 2 * MINUTE, replicaset=_RS, owner=_CHECKOUT, node="node-a"),
        _pod_point("db-0", base, owner=("statefulset", "db")),
        _pod_point(_POD, base, replicaset=_RS, owner=_CHECKOUT, namespace="other"),
        _pod_point(_POD, base, replicaset=_RS, owner=_CHECKOUT, cluster="dev"),
        _pod_point("Z-0", base),  # no workload; upper case before lower in byte order
        _object_point("deployment", "checkout", base),  # no pod
    ])
    found = await store.k8s_pod_workloads(tenant, K8sPodQuery(start=base, end=base + HOUR))

    assert not found.capped
    assert [(p.cluster, p.namespace, p.pod) for p in found.pods] == [
        ("dev", "shop", _POD), ("prod", "other", _POD), ("prod", "shop", "Z-0"), ("prod", "shop", _POD),
        ("prod", "shop", _POD_B), ("prod", "shop", "db-0"),
    ]
    bare, pod, pod_b, db = found.pods[2:]
    assert (pod.uid, pod.node, pod.replicaset, pod.workload_kind, pod.workload_name, pod.workload_by_name) == (
        f"uid-{_POD}", "node-2", _RS, "deployment", "checkout", False,
    )
    assert (pod.first_at, pod.last_at) == (base, base + 5 * MINUTE)
    assert (pod_b.node, pod_b.first_at, pod_b.last_at) == ("node-b", base + 2 * MINUTE, base + 2 * MINUTE)
    assert (bare.uid, bare.replicaset, bare.workload_kind, bare.workload_name) == ("uid-Z-0", "", "", "")
    assert (db.replicaset, db.workload_kind, db.workload_name) == ("", "statefulset", "db")

    async def pods(**filters) -> list[tuple[str, str, str]]:
        read = await store.k8s_pod_workloads(tenant, K8sPodQuery(start=base, end=base + HOUR, **filters))
        return [(p.cluster, p.namespace, p.pod) for p in read.pods]

    assert await pods(workload_kind="deployment", workload_name="checkout") == [
        ("dev", "shop", _POD), ("prod", "other", _POD), ("prod", "shop", _POD), ("prod", "shop", _POD_B),
    ]
    assert await pods(cluster="prod", namespace="shop") == [
        ("prod", "shop", "Z-0"), ("prod", "shop", _POD), ("prod", "shop", _POD_B), ("prod", "shop", "db-0"),
    ]
    assert await pods(pods=[_POD]) == [("dev", "shop", _POD), ("prod", "other", _POD), ("prod", "shop", _POD)]
    assert await pods(workload_kind="statefulset", workload_name="db") == [("prod", "shop", "db-0")]
    assert await pods(pods=[]) == await pods()  # an empty list names no filter
    two = await store.k8s_pod_workloads(tenant, K8sPodQuery(start=base, end=base + HOUR, limit=2))
    assert two.capped and two.pods == found.pods[:2]
    six = await store.k8s_pod_workloads(tenant, K8sPodQuery(start=base, end=base + HOUR, limit=6))
    assert not six.capped and six.pods == found.pods
    with pytest.raises(ValueError):
        K8sPodQuery(workload_kind="deployment")


async def test_a_pod_whose_points_name_only_its_replicaset_gets_its_deployment_by_name(store):
    """Where the Collector names no pod's Deployment, a pod whose points name only its ReplicaSet is the Deployment's
    that its name says, when the Deployment's own data is there and nothing sent says otherwise."""
    base = _base()
    bare = [
        _pod_point(_POD, base, replicaset=_RS),
        _pod_point(_POD, base + MINUTE, replicaset=_RS, container="app"),
    ]
    deployment = _object_point("deployment", "checkout", base, value=2.0)

    async def workload_of(points: list[K8sMetricPoint], pod: str = _POD) -> tuple[str, str, bool]:
        tenant = _tenant()
        await store.write_k8s_metric_points(tenant, points)
        query = K8sPodQuery(start=base, end=base + HOUR, cluster="prod", namespace="shop", pods=[pod])
        found = (await store.k8s_pod_workloads(tenant, query)).pods
        assert [p.pod for p in found] == [pod]
        return found[0].workload_kind, found[0].workload_name, found[0].workload_by_name

    stays = ("replicaset", _RS, False)
    assert await workload_of([*bare, deployment]) == ("deployment", "checkout", True)
    # The Deployment must be there: in the range, the cluster and the namespace.
    assert await workload_of(bare) == stays
    assert await workload_of([*bare, _object_point("deployment", "checkout", base - MINUTE)]) == stays
    assert await workload_of([*bare, _object_point("deployment", "checkout", base, namespace="other")]) == stays
    assert await workload_of([*bare, _object_point("deployment", "checkout", base, cluster="dev")]) == stays
    # Its workload's own points count as the Deployment's: a pod's point naming it.
    other_pod = _pod_point("checkout-5c6d7-bcdfg", base, replicaset="checkout-5c6d7", owner=_CHECKOUT, cluster="dev")
    assert await workload_of([*bare, other_pod]) == stays  # in another cluster
    # What the data reports wins: a point naming that ReplicaSet with Deployment other.
    reported = _object_point("replicaset", _RS, base, owner=("deployment", "other"))
    assert await workload_of([*bare, deployment, reported]) == stays
    # The processor's silence counts: where another pod's point names Deployment cart, even in another namespace, the
    # Collector names every labelled pod's Deployment, so this pod has no pod-template-hash label of its ReplicaSet.
    cart = _pod_point("cart-5c6d7-bcdfg", base, replicaset="cart-5c6d7", owner=("deployment", "cart"), namespace="store")
    assert await workload_of([*bare, deployment, cart]) == stays
    # checkout-v2's ReplicaSet beside checkout is not checkout's.
    v2_pod = f"{_V2_RS}-bcgnq"
    assert await workload_of([_pod_point(v2_pod, base, replicaset=_V2_RS), deployment], v2_pod) == (
        "replicaset", _V2_RS, False,
    )

    # A Deployment's filter takes the pods its name gives it.
    tenant = _tenant()
    await store.write_k8s_metric_points(tenant, [*bare, deployment])
    read = await store.k8s_pod_workloads(
        tenant, K8sPodQuery(start=base, end=base + HOUR, workload_kind="deployment", workload_name="checkout"),
    )
    assert [(p.pod, p.replicaset, p.workload_by_name) for p in read.pods] == [(_POD, _RS, True)]
    by_replicaset = K8sPodQuery(start=base, end=base + HOUR, workload_kind="replicaset", workload_name=_RS)
    assert (await store.k8s_pod_workloads(tenant, by_replicaset)).pods == []


async def test_k8s_workload_events_read_a_deployments_replicaset_and_pod_events(store):
    tenant, base = _tenant(), _base()
    v2 = ("deployment", "checkout-v2")
    await store.write_k8s_metric_points(tenant, [
        _object_point("deployment", "checkout", base),
        _pod_point(_POD, base, replicaset=_RS, owner=_CHECKOUT),
        _object_point("deployment", "checkout-v2", base),
        _pod_point(f"{_V2_RS}-bcgnq", base, replicaset=_V2_RS, owner=v2),
        _pod_point("cart-5c6d7-bcdfg", base, replicaset="cart-5c6d7", owner=("deployment", "cart")),
        _object_point("statefulset", "db", base),
        _pod_point("db-0", base, owner=("statefulset", "db")),
    ])

    def at(minutes: int) -> datetime:
        return base + timedelta(minutes=minutes)

    await store.write_k8s_events(tenant, [
        _k8s_event("scaled", at(1), reason="ScalingReplicaSet", kind="Normal", object_kind="deployment",
                   object_name="checkout"),
        _k8s_event("created", at(2), reason="SuccessfulCreate", kind="Normal", object_kind="replicaset",
                   object_name=_RS),
        # A new ReplicaSet that made no pod: known only by its name and its event.
        _k8s_event("failed-create", at(3), reason="FailedCreate", object_kind="replicaset", object_name=_NEW_RS),
        _k8s_event("backoff", at(4), object_name=_POD),
        # A pod that lived between two collections: no points, its ReplicaSet's by name.
        _k8s_event("killing", at(5), reason="Killing", kind="Normal", object_name=_GONE_POD),
        # None of these is checkout's.
        _k8s_event("v2-scaled", at(6), object_kind="deployment", object_name="checkout-v2"),
        _k8s_event("v2-created", at(6), object_kind="replicaset", object_name=_V2_RS),
        _k8s_event("v2-backoff", at(6), object_name=f"{_V2_RS}-bcgnq"),
        _k8s_event("v2-gone", at(6), object_name=f"{_V2_RS}-zx2q4"),
        _k8s_event("cart", at(6), object_name="cart-5c6d7-bcdfg"),
        _k8s_event("other-namespace", at(6), namespace="other", object_kind="deployment", object_name="checkout"),
        _k8s_event("other-cluster", at(6), cluster="dev", object_kind="deployment", object_name="checkout"),
        _k8s_event("node", at(6), reason="NodeNotReady", object_kind="node", object_name="checkout"),
        _k8s_event("db-scaled", at(7), reason="SuccessfulCreate", kind="Normal", object_kind="statefulset",
                   object_name="db"),
        _k8s_event("db-backoff", at(7), object_name="db-0"),
        _k8s_event("db-gone", at(7), object_name="db-1"),  # a StatefulSet's pods are read by their points only
    ])

    async def events(kind: str, name: str) -> list:
        query = K8sWorkloadEventQuery(
            start=base, end=base + HOUR, cluster="prod", namespace="shop", workload_kind=kind, workload_name=name,
        )
        return await store.k8s_workload_events(tenant, query)

    found = await events("deployment", "checkout")
    assert [(e.uid, e.object_kind, e.object_name, e.via, e.by_name) for e in found] == [
        ("killing", "pod", _GONE_POD, "pod", True),
        ("backoff", "pod", _POD, "pod", False),
        ("failed-create", "replicaset", _NEW_RS, "replicaset", True),
        ("created", "replicaset", _RS, "replicaset", False),
        ("scaled", "deployment", "checkout", "workload", False),
    ]
    assert [(e.seen_at, e.reason, e.type, e.cluster, e.namespace) for e in found[:1]] == [
        (at(5), "Killing", "Normal", "prod", "shop"),
    ]
    assert [(e.uid, e.via) for e in await events("deployment", "checkout-v2")] == [
        ("v2-scaled", "workload"), ("v2-gone", "pod"), ("v2-created", "replicaset"), ("v2-backoff", "pod"),
    ]
    assert [(e.uid, e.via, e.by_name) for e in await events("statefulset", "db")] == [
        ("db-scaled", "workload", False), ("db-backoff", "pod", False),
    ]
    assert await events("deployment", "nothing") == []


async def test_k8s_workload_events_read_each_event_as_k8s_events_does(store):
    tenant, base = _tenant(), _base()
    v2_pod = f"{_V2_RS}-bcgnq"
    await store.write_k8s_metric_points(tenant, [
        _object_point("deployment", "checkout", base),
        _pod_point(_POD, base, replicaset=_RS, owner=_CHECKOUT),
        _pod_point(v2_pod, base, replicaset=_V2_RS, owner=("deployment", "checkout-v2")),
    ])
    first = base - 10 * MINUTE
    await store.write_k8s_events(tenant, [
        # Two observations of one event: the newest, with the earliest first time.
        _k8s_event("a", base, count=1, object_name=_POD).model_copy(update={"first_seen": first}),
        _k8s_event("a", base + 2 * MINUTE, count=3, object_name=_POD),
        _k8s_event("b", base + 2 * MINUTE, reason="Pulled", kind="Normal", object_name=_POD),
        _k8s_event("c", base + MINUTE, reason="ScalingReplicaSet", kind="Normal", object_kind="deployment",
                   object_name="checkout"),
        # checkout-v2's pod's, newer, its name starting as checkout's pods' do: never take a place.
        *(_k8s_event(f"v2-{i}", base + 3 * MINUTE, object_name=v2_pod) for i in range(5)),
    ])

    async def uids(**filters) -> list:
        query = K8sWorkloadEventQuery(
            start=base, end=base + HOUR, cluster="prod", namespace="shop", workload_kind="deployment",
            workload_name="checkout", **filters,
        )
        return await store.k8s_workload_events(tenant, query)

    found = await uids()
    # Newest first; at one time, the higher uid first.
    assert [(e.uid, e.count, e.seen_at, e.first_seen) for e in found] == [
        ("b", 1, base + 2 * MINUTE, base + 2 * MINUTE), ("a", 3, base + 2 * MINUTE, first),
        ("c", 1, base + MINUTE, base + MINUTE),
    ]
    assert await uids(limit=2) == found[:2]
    assert [e.uid for e in await uids(limit=1)] == ["b"]
    assert [e.uid for e in await uids(reasons=["BackOff"])] == ["a"]
    assert [e.uid for e in await uids(reasons=["Pulled", "ScalingReplicaSet"])] == ["b", "c"]
    assert [e.uid for e in await uids(warnings_only=True)] == ["a"]
    # Each as k8s_events reads it.
    plain = await store.k8s_events(tenant, K8sEventQuery(start=base, end=base + HOUR, namespace="shop"))
    assert [K8sEvent(**e.model_dump(exclude={"via", "by_name"})) for e in found] == [
        e for e in plain if e.uid in {"a", "b", "c"}
    ]


async def test_k8s_workload_events_read_the_pods_with_no_points_of_a_replicaset_its_points_report(store):
    """A ReplicaSet whose name isn't the Deployment's (one it adopted), owned by what its pods' points report: its pod
    with no points is the Deployment's by name, through that ReplicaSet; a pod of a ReplicaSet no point names isn't."""
    tenant, base = _tenant(), _base()
    await store.write_k8s_metric_points(tenant, [
        _object_point("deployment", "checkout", base),
        _pod_point("legacy-5c6d7-bcdfg", base, replicaset="legacy-5c6d7", owner=_CHECKOUT),
    ])
    await store.write_k8s_events(tenant, [
        _k8s_event("seen", base + MINUTE, object_name="legacy-5c6d7-bcdfg"),
        _k8s_event("pointless", base + 2 * MINUTE, reason="FailedScheduling", object_name="legacy-5c6d7-hjklm"),
        _k8s_event("stranger", base + 3 * MINUTE, object_name="legacy-9f8b7-bcdfg"),
    ])
    query = K8sWorkloadEventQuery(
        start=base, end=base + HOUR, cluster="prod", namespace="shop", workload_kind="deployment",
        workload_name="checkout",
    )
    found = await store.k8s_workload_events(tenant, query)
    assert [(e.uid, e.via, e.by_name) for e in found] == [("pointless", "pod", True), ("seen", "pod", False)]


def _buckets(series) -> list[tuple]:
    return [(b.at, b.count, b.sum, b.min, b.max, b.last) for b in series.buckets]


async def test_k8s_metric_series_bucket_each_series_over_time(store):
    """Buckets of 1, 5 and 420 minutes (7 hours, which doesn't divide a day: multiples of 7 hours since the epoch, not
    since midnight), only those with points; last is the highest of a bucket's newest points. Values are whole or
    halves, so every store's sums agree to the bit."""
    tenant, base = _tenant(), _base()

    def at(minutes: int, seconds: int = 0) -> datetime:
        return base + timedelta(minutes=minutes, seconds=seconds)

    await store.write_k8s_metric_points(tenant, [
        _k8s_point("app", at(0), 1.0), _k8s_point("app", at(0, 30), 3.0), _k8s_point("app", at(1, 15), 2.0),
        _k8s_point("app", at(6), 4.5),
        _k8s_point("app", at(7, 10), 5.0), _k8s_point("app", at(7, 10), 7.0),  # at one time, the lower written first
        _k8s_point("checkout-1", at(2), 0.5, metric="k8s.pod.phase", kind="pod"),
        _k8s_point("B", at(3), 1.0),  # upper case before lower in byte order
    ])

    async def read(step: timedelta):
        found = await store.k8s_metric_series(tenant, K8sSeriesQuery(start=base, end=base + HOUR, step=step))
        assert not found.capped
        return found

    minutes = await read(MINUTE)
    values = await store.k8s_metric_values(tenant, K8sMetricQuery(start=base, end=base + HOUR))
    assert [(s.object_name, s.metric_name, s.pod) for s in minutes.series] == [
        (v.object_name, v.metric_name, v.pod) for v in values.values
    ] == [("B", "k8s.container.restarts", "checkout-1"), ("app", "k8s.container.restarts", "checkout-1"),
          ("checkout-1", "k8s.pod.phase", "checkout-1")]
    bee, app, pod = minutes.series
    assert (app.cluster, app.namespace, app.object_kind, app.attributes) == ("prod", "shop", "container", {})
    assert (app.workload_kind, app.workload_name, app.workload_by_name) == ("deployment", "checkout", False)
    assert _buckets(app) == [
        (at(0), 2, 4.0, 1.0, 3.0, 3.0), (at(1), 1, 2.0, 2.0, 2.0, 2.0), (at(6), 1, 4.5, 4.5, 4.5, 4.5),
        (at(7), 2, 12.0, 5.0, 7.0, 7.0),
    ]
    assert _buckets(bee) == [(at(3), 1, 1.0, 1.0, 1.0, 1.0)]
    assert _buckets(pod) == [(at(2), 1, 0.5, 0.5, 0.5, 0.5)]
    five = (await read(5 * MINUTE)).series[1]
    assert _buckets(five) == [(at(0), 3, 6.0, 1.0, 3.0, 2.0), (at(5), 3, 16.5, 4.5, 7.0, 7.0)]
    seven_hours = 420 * MINUTE
    [bucket] = (await read(seven_hours)).series[1].buckets
    assert bucket.at == floor_to(base, seven_hours)
    assert (bucket.at - datetime(1970, 1, 1, tzinfo=timezone.utc)) % seven_hours == timedelta(0)
    assert (bucket.count, bucket.sum, bucket.min, bucket.max, bucket.last) == (6, 22.5, 1.0, 7.0, 7.0)


async def test_k8s_metric_series_of_a_deployment_take_its_replicasets_series(store):
    """A ReplicaSet's own series names no Deployment: a Deployment's filter takes those of its ReplicaSets a pod's point
    names with it, and those its name gives it."""
    tenant, base = _tenant(), _base()
    await store.write_k8s_metric_points(tenant, [
        _object_point("deployment", "checkout", base, value=3.0),
        _object_point("replicaset", _RS, base, value=3.0),
        _pod_point(_POD, base, replicaset=_RS, owner=_CHECKOUT),
        _object_point("replicaset", _NEW_RS, base, value=1.0),  # no pods yet
        _object_point("deployment", "checkout-v2", base),
        _object_point("replicaset", _V2_RS, base),
        # cache's Deployment has points only in another namespace.
        _object_point("replicaset", "cache-7b9c8d", base),
        _object_point("deployment", "cache", base, namespace="other"),
    ])

    async def series(**filters) -> list[tuple]:
        found = await store.k8s_metric_series(tenant, K8sSeriesQuery(start=base, end=base + HOUR, **filters))
        return [
            (s.namespace, s.object_kind, s.object_name, s.metric_name, s.workload_kind, s.workload_name,
             s.workload_by_name)
            for s in found.series
        ]

    assert await series(workload_kind="deployment", workload_name="checkout") == [
        ("shop", "deployment", "checkout", "k8s.deployment.desired", "deployment", "checkout", False),
        ("shop", "pod", _POD, "k8s.pod.ready", "deployment", "checkout", False),
        ("shop", "replicaset", _NEW_RS, "k8s.replicaset.desired", "deployment", "checkout", True),
        ("shop", "replicaset", _RS, "k8s.replicaset.desired", "deployment", "checkout", False),
    ]
    assert await series(workload_kind="deployment", workload_name="cache") == [
        ("other", "deployment", "cache", "k8s.deployment.desired", "deployment", "cache", False),
    ]
    assert await series(object_kind="replicaset", namespace="shop") == [
        ("shop", "replicaset", "cache-7b9c8d", "k8s.replicaset.desired", "replicaset", "cache-7b9c8d", False),
        ("shop", "replicaset", _NEW_RS, "k8s.replicaset.desired", "deployment", "checkout", True),
        ("shop", "replicaset", _RS, "k8s.replicaset.desired", "deployment", "checkout", False),
        ("shop", "replicaset", _V2_RS, "k8s.replicaset.desired", "deployment", "checkout-v2", True),
    ]
    assert await series(workload_kind="replicaset", workload_name=_RS) == []
    assert await series(object_kind="replicaset", object_name=_RS) == [
        ("shop", "replicaset", _RS, "k8s.replicaset.desired", "deployment", "checkout", False),
    ]
    with pytest.raises(ValueError):
        K8sSeriesQuery(object_name=_RS)
    with pytest.raises(ValueError):
        K8sSeriesQuery(workload_name="checkout")


async def test_k8s_metric_series_start_where_the_store_still_holds_whole_buckets(store, monkeypatch):
    """``held_from``: None while the store holds everything; no earlier than the bucket a store's start falls in; after
    a raw retention pass, the horizon rounded up to the step. No bucket starts before it."""
    now = datetime.now(timezone.utc)
    step = HOUR

    def query(start: datetime, end: datetime = now) -> K8sSeriesQuery:
        return K8sSeriesQuery(start=start, end=end, step=step, object_kind="container")

    tenant = _tenant()
    await store.write_k8s_metric_points(tenant, [
        _k8s_point("app", now - 3 * HOUR, 1.0), _k8s_point("app", now - 10 * MINUTE, 2.0),
    ])
    if hasattr(store, "_started_at"):  # the ClickHouse test store's began 400 days back
        monkeypatch.setattr(store, "_started_at", None)
    if isinstance(store, clickhouse_module.ClickHouseTelemetryStore):
        await store.apply_retention(RetentionSettings(raw_days=0))  # keeps everything
    whole = await store.k8s_metric_series(tenant, query(now - 4 * HOUR), now=now)
    assert whole.held_from is None
    assert [[b.at for b in s.buckets] for s in whole.series] == [[floor_to(now - 3 * HOUR, step), floor_to(now - 10 * MINUTE, step)]]

    if hasattr(store, "_started_at"):
        began = floor_to(now - 2 * HOUR, step) + 17 * MINUTE  # a bucket after the first point's, at any clock
        monkeypatch.setattr(store, "_started_at", began)
        started = await store.k8s_metric_series(tenant, query(now - 4 * HOUR), now=now)
        assert started.held_from == floor_to(began, step)
        assert [b.at for b in started.series[0].buckets] == [floor_to(now - 10 * MINUTE, step)]
        monkeypatch.setattr(store, "_started_at", None)

    if isinstance(store, PostgresTelemetryStore):  # as production builds it; a pass deletes up to the same horizon
        store = PostgresTelemetryStore(store._storage, build_index=False, retention_days=7)
    else:
        await store.apply_retention(RetentionSettings(raw_days=7))
    horizon = await store.span_retention_horizon(now=now)
    held_from = ceil_to(horizon, step)
    tenant = _tenant()
    points = [_k8s_point("app", held_from + 5 * MINUTE, 1.0), _k8s_point("app", now - 10 * MINUTE, 2.0)]
    if held_from - horizon > timedelta(seconds=2):  # a point the pass kept, in a bucket it cut through
        points.append(_k8s_point("app", horizon + (held_from - horizon) / 2, 100.0))
    await store.write_k8s_metric_points(tenant, points)

    found = await store.k8s_metric_series(tenant, query(now - timedelta(days=7)), now=now)
    assert found.held_from == held_from
    [series] = found.series
    assert [(b.at, b.count, b.sum) for b in series.buckets] == [
        (held_from, 1, 1.0), (floor_to(now - 10 * MINUTE, step), 1, 2.0),
    ]
    before = await store.k8s_metric_series(tenant, query(now - timedelta(days=7), held_from), now=now)
    assert before.series == [] and before.held_from == held_from


def _unplaced(pod_uid: str = "", cluster_uid: str = "", **names: str) -> dict:
    """A span's resource from a Collector that names no cluster: the k8sattributes processor's namespace and
    Deployment, and the uids asked for."""
    resource = {"k8s.namespace.name": "shop", "k8s.deployment.name": "checkout", **names}
    if pod_uid:
        resource["k8s.pod.uid"] = pod_uid
    if cluster_uid:
        resource["k8s.cluster.uid"] = cluster_uid
    return resource


def _clusters(found) -> list[tuple]:
    return [
        (c.service_name, c.namespace, c.workload_kind, c.workload_name, c.cluster, c.matched_by, c.last_seen)
        for c in found
    ]


async def test_service_clusters_match_spans_with_no_cluster_by_uid(store):
    tenant, base = _tenant(), _base()
    await store.write_k8s_metric_points(tenant, [
        _pod_point(_POD, base, replicaset=_RS, owner=_CHECKOUT, uid="u1", cluster="shop-prod", cluster_uid="c-prod"),
        _pod_point(_POD_B, base, replicaset=_RS, owner=_CHECKOUT, uid="u2", cluster="shop-eu", cluster_uid="c-eu"),
    ])

    def at(minutes: int) -> datetime:
        return base + timedelta(minutes=minutes)

    await store.write_spans(tenant, [
        _span("checkout", "GET /cart", at(1), resource=_unplaced("u1")),
        _span("checkout", "GET /cart", at(2), resource=_unplaced("u1")),
        _span("checkout", "GET /cart", at(3), resource=_unplaced("u2")),
        _span("checkout", "GET /cart", at(4), resource=_unplaced(cluster_uid="c-eu")),
        # The cluster's uid says one cluster and the pod's another: the cluster's uid wins.
        _span("checkout", "GET /cart", at(5), resource=_unplaced("u2", "c-prod")),
        _span("checkout", "GET /cart", at(6), resource=_unplaced("u9", "c-9")),  # known to no cluster's points
        # A span that names its cluster is service_workloads'; another service's isn't asked for.
        _span("checkout", "GET /cart", at(7), resource=_unplaced("u1", **{"k8s.cluster.name": "shop-prod"})),
        _span("cart", "GET /", at(7), resource=_unplaced("u1")),
    ])
    found = await store.service_clusters(tenant, ServiceClusterQuery(services=["checkout"], start=base, end=base + HOUR))

    placed = ("checkout", "shop", "deployment", "checkout")
    assert _clusters(found) == [
        (*placed, "", "", at(6)),
        (*placed, "shop-eu", "cluster_uid", at(4)),
        (*placed, "shop-eu", "pod_uid", at(3)),
        (*placed, "shop-prod", "cluster_uid", at(5)),
        (*placed, "shop-prod", "pod_uid", at(2)),
    ]
    both = await store.service_clusters(tenant, ServiceClusterQuery(services=["cart", "checkout"], start=base, end=base + HOUR))
    assert _clusters(both)[0] == ("cart", "shop", "deployment", "checkout", "shop-prod", "pod_uid", at(7))
    assert _clusters(both)[1:] == _clusters(found)
    # The names stored stay as sent.
    assert [(w.service_name, w.cluster) for w in await store.service_workloads(tenant, base)] == [
        ("cart", ""), ("checkout", ""), ("checkout", "shop-prod"),
    ]


async def test_service_clusters_never_match_by_a_workloads_name(store):
    """A cluster that sends spans and no cluster data of its own would be matched to another that runs a workload of
    that name: spans with no uid stay unplaced, whatever the points name."""
    tenant, base = _tenant(), _base()
    await store.write_k8s_metric_points(tenant, [
        _pod_point(_POD, base, replicaset=_RS, owner=_CHECKOUT, cluster="shop-prod", cluster_uid="c-prod"),
        _object_point("deployment", "checkout", base, cluster="shop-prod"),
    ])
    await store.write_spans(tenant, [_span("checkout", "GET /cart", base + MINUTE, resource=_unplaced())])
    found = await store.service_clusters(tenant, ServiceClusterQuery(services=["checkout"], start=base, end=base + HOUR))
    assert _clusters(found) == [("checkout", "shop", "deployment", "checkout", "", "", base + MINUTE)]


async def test_the_k8s_workload_reads_take_a_range_over_an_hour(store):
    """Data over 3 hours: a read from 3 hours back takes it all; one with no start, the last hour."""
    tenant, now = _tenant(), datetime.now(timezone.utc)
    times = [now - 170 * MINUTE, now - 100 * MINUTE, now - 30 * MINUTE]
    pods = [f"{_RS}-{suffix}" for suffix in ("bcdfg", "hjklm", "npqrs")]
    three_hours = {"start": now - 3 * HOUR, "end": now}
    await store.write_k8s_metric_points(tenant, [
        _pod_point(pod, when, replicaset=_RS, owner=_CHECKOUT) for pod, when in zip(pods, times, strict=True)
    ])

    # k8s_pod_workloads
    found = await store.k8s_pod_workloads(tenant, K8sPodQuery(**three_hours), now=now)
    assert [p.pod for p in found.pods] == pods
    assert [p.pod for p in (await store.k8s_pod_workloads(tenant, K8sPodQuery(), now=now)).pods] == pods[2:]
    # k8s_workload_events
    await store.write_k8s_events(tenant, [
        _k8s_event(f"e{i}", when, object_kind="deployment", object_name="checkout") for i, when in enumerate(times)
    ])
    workload = {"cluster": "prod", "namespace": "shop", "workload_kind": "deployment", "workload_name": "checkout"}
    events = await store.k8s_workload_events(tenant, K8sWorkloadEventQuery(**three_hours, **workload), now=now)
    assert [e.uid for e in events] == ["e2", "e1", "e0"]
    recent = await store.k8s_workload_events(tenant, K8sWorkloadEventQuery(**workload), now=now)
    assert [e.uid for e in recent] == ["e2"]
    # k8s_metric_series
    series = await store.k8s_metric_series(tenant, K8sSeriesQuery(**three_hours, object_kind="pod"), now=now)
    assert [(s.object_name, [b.at for b in s.buckets]) for s in series.series] == [
        (pod, [floor_to(when, MINUTE)]) for pod, when in zip(pods, times, strict=True)
    ]
    recent_series = await store.k8s_metric_series(tenant, K8sSeriesQuery(object_kind="pod"), now=now)
    assert [s.object_name for s in recent_series.series] == pods[2:]
    # service_clusters
    await store.write_spans(tenant, [
        _span("checkout", "op", when, resource=_unplaced(f"uid-{pod}", **{"k8s.deployment.name": f"w{i}"}))
        for i, (pod, when) in enumerate(zip(pods, times, strict=True))
    ])
    clusters = await store.service_clusters(tenant, ServiceClusterQuery(services=["checkout"], **three_hours), now=now)
    assert [(c.workload_name, c.cluster, c.matched_by) for c in clusters] == [
        ("w0", "prod", "pod_uid"), ("w1", "prod", "pod_uid"), ("w2", "prod", "pod_uid"),
    ]
    recent_clusters = await store.service_clusters(tenant, ServiceClusterQuery(services=["checkout"]), now=now)
    assert [c.workload_name for c in recent_clusters] == ["w2"]


async def test_the_k8s_workload_reads_stay_with_their_tenant(store):
    tenant, other, base = _tenant(), _tenant(), _base()
    window = {"start": base, "end": base + HOUR}
    both = ((tenant, "mine", base), (other, "theirs", base + MINUTE))  # the other's is newer, with the same uid
    for who, name, when in both:
        await store.write_k8s_metric_points(who, [
            _pod_point(f"{name}-pod", when, owner=_CHECKOUT), _pod_point(f"{name}-placed", when, uid="u1", cluster=name),
        ])

    # k8s_pod_workloads
    pods = await store.k8s_pod_workloads(tenant, K8sPodQuery(**window))
    assert [p.pod for p in pods.pods] == ["mine-placed", "mine-pod"]
    # k8s_workload_events
    for who, name, when in both:
        await store.write_k8s_events(who, [_k8s_event(f"{name}-event", when, object_kind="deployment", object_name="checkout")])
    query = K8sWorkloadEventQuery(
        **window, cluster="prod", namespace="shop", workload_kind="deployment", workload_name="checkout",
    )
    assert [e.uid for e in await store.k8s_workload_events(tenant, query)] == ["mine-event"]
    # k8s_metric_series
    series = await store.k8s_metric_series(tenant, K8sSeriesQuery(**window))
    assert [s.object_name for s in series.series] == ["mine-placed", "mine-pod"]
    # service_clusters
    for who, _, when in both:
        await store.write_spans(who, [_span("checkout", "op", when, resource=_unplaced("u1"))])
    clusters = await store.service_clusters(tenant, ServiceClusterQuery(services=["checkout"], **window))
    assert [(c.cluster, c.matched_by) for c in clusters] == [("mine", "pod_uid")]


async def test_k8s_workload_read_queries_over_the_limits_are_refused(store):
    tenant, base = _tenant(), _base()
    window = {"start": base, "end": base + HOUR}
    week_and_more = {"start": base - timedelta(days=7, minutes=1), "end": base}

    # k8s_pod_workloads
    for query in (
        K8sPodQuery(**window, limit=0),
        K8sPodQuery(**window, limit=base_module.MAX_K8S_PODS + 1),
        K8sPodQuery(**window, pods=[f"p{i}" for i in range(base_module.MAX_K8S_PODS_NAMED + 1)]),
        K8sPodQuery(**week_and_more),
    ):
        with pytest.raises(TelemetryRequestError):
            await store.k8s_pod_workloads(tenant, query)
    most = K8sPodQuery(
        **window, pods=[f"p{i}" for i in range(base_module.MAX_K8S_PODS_NAMED)], limit=base_module.MAX_K8S_PODS,
    )
    assert (await store.k8s_pod_workloads(tenant, most)).pods == []
    with pytest.raises(ValueError):
        K8sPodQuery(workload_name="checkout")
    # k8s_workload_events
    workload = {"namespace": "shop", "workload_kind": "deployment", "workload_name": "checkout"}
    for query in (
        K8sWorkloadEventQuery(**window, **workload, limit=0),
        K8sWorkloadEventQuery(**window, **workload, limit=MAX_K8S_EVENTS + 1),
        K8sWorkloadEventQuery(**window, **workload, reasons=[f"r{i}" for i in range(MAX_K8S_EVENT_REASONS + 1)]),
        K8sWorkloadEventQuery(**week_and_more, **workload),
    ):
        with pytest.raises(TelemetryRequestError):
            await store.k8s_workload_events(tenant, query)
    with pytest.raises(ValueError):
        K8sWorkloadEventQuery(namespace="shop", workload_kind="deployment")
    # k8s_metric_series
    cells = base_module.MAX_K8S_SERIES_CELLS
    for query in (
        K8sSeriesQuery(**window, limit=0),
        K8sSeriesQuery(**window, limit=MAX_K8S_SERIES + 1),
        K8sSeriesQuery(**window, metric_names=[f"m{i}" for i in range(MAX_K8S_METRIC_NAMES + 1)]),
        K8sSeriesQuery(**window, limit=cells // 60 + 1),  # 60 buckets a series: over the cells
        K8sSeriesQuery(**window, step=timedelta(seconds=90)),
        K8sSeriesQuery(**window, step=timedelta(seconds=30)),
        K8sSeriesQuery(**window, step=timedelta(days=1, minutes=1)),
        K8sSeriesQuery(**week_and_more, step=timedelta(days=1)),
    ):
        with pytest.raises(TelemetryRequestError):
            await store.k8s_metric_series(tenant, query)
    for query in (
        K8sSeriesQuery(**window, limit=cells // 60),
        K8sSeriesQuery(start=base - timedelta(days=6), end=base + HOUR, step=timedelta(days=1), limit=MAX_K8S_SERIES),
    ):
        found = await store.k8s_metric_series(tenant, query)
        assert found.series == [] and not found.capped
    with pytest.raises(ValueError):
        K8sSeriesQuery(workload_kind="deployment")
    # service_clusters
    for query in (
        ServiceClusterQuery(services=[], **window),
        ServiceClusterQuery(services=[f"s{i}" for i in range(base_module.MAX_SERVICE_CLUSTER_SERVICES + 1)], **window),
        ServiceClusterQuery(services=["checkout"], **week_and_more),
    ):
        with pytest.raises(TelemetryRequestError):
            await store.service_clusters(tenant, query)
    most_services = [f"s{i}" for i in range(base_module.MAX_SERVICE_CLUSTER_SERVICES)]
    assert await store.service_clusters(tenant, ServiceClusterQuery(services=most_services, **window)) == []


async def test_the_k8s_workload_reads_never_read_past_their_retention_horizon(store):
    """A pass keeping a day of raw telemetry and three of logs: the pods, series and clusters nothing from before the
    raw horizon, whether or not it is deleted yet (Postgres reads by the horizon as production builds it); the events
    nothing from before the log horizon."""
    tenant, now = _tenant(), datetime.now(timezone.utc)
    old, between, fresh = now - timedelta(days=4), now - timedelta(days=2), now - HOUR
    window = {"start": now - timedelta(days=5), "end": now}
    retention = RetentionSettings(raw_days=1, log_days=3)

    def pod(when: datetime, name: str) -> K8sMetricPoint:
        return _pod_point(f"{_RS}-{name}", when, replicaset=_RS, owner=_CHECKOUT)

    def span(when: datetime, name: str) -> SpanRecord:
        return _span("checkout", "op", when, resource=_unplaced(f"uid-{_RS}-{name}", **{"k8s.deployment.name": name}))

    await store.write_k8s_metric_points(tenant, [pod(old, "bcdfg"), pod(between, "hjklm"), pod(fresh, "npqrs")])
    await store.write_spans(tenant, [span(old, "bcdfg"), span(between, "hjklm"), span(fresh, "npqrs")])
    await store.write_k8s_events(tenant, [
        _k8s_event(name, when, object_kind="deployment", object_name="checkout")
        for name, when in (("old", old), ("between", between), ("fresh", fresh))
    ])
    await store.apply_retention(retention)
    if isinstance(store, PostgresTelemetryStore):
        store = PostgresTelemetryStore(store._storage, build_index=False, retention_days=retention.raw_days)
    # Written after the pass, past the raw horizon: not deleted, and never read.
    await store.write_k8s_metric_points(tenant, [pod(between, "xzvwt")])
    await store.write_spans(tenant, [span(between, "xzvwt")])

    # k8s_pod_workloads
    pods = await store.k8s_pod_workloads(tenant, K8sPodQuery(**window), now=now)
    assert [p.pod for p in pods.pods] == [f"{_RS}-npqrs"]
    # k8s_workload_events
    query = K8sWorkloadEventQuery(
        **window, cluster="prod", namespace="shop", workload_kind="deployment", workload_name="checkout",
    )
    assert [e.uid for e in await store.k8s_workload_events(tenant, query, now=now)] == ["fresh", "between"]
    # k8s_metric_series
    series = await store.k8s_metric_series(tenant, K8sSeriesQuery(**window, step=HOUR), now=now)
    assert [s.object_name for s in series.series] == [f"{_RS}-npqrs"]
    # service_clusters
    clusters = await store.service_clusters(tenant, ServiceClusterQuery(services=["checkout"], **window), now=now)
    assert [(c.workload_name, c.cluster) for c in clusters] == [("npqrs", "prod")]


async def test_the_k8s_workload_reads_take_long_lists(store):
    """The lists a read sends with its query (pod names, the names it ties, series keys, uids), longer than one query
    parameter holds: each read takes all of them."""
    tenant, base = _tenant(), _base()
    window = {"start": base, "end": base + HOUR}

    # k8s_pod_workloads
    named = [f"{_RS}-{'b' * 200}{i:05d}" for i in range(base_module.MAX_K8S_PODS_NAMED)]
    await store.write_k8s_metric_points(tenant, [_pod_point(named[-1], base, replicaset=_RS, owner=_CHECKOUT)])
    found = await store.k8s_pod_workloads(tenant, K8sPodQuery(**window, pods=named))
    assert [p.pod for p in found.pods] == [named[-1]]
    # k8s_workload_events
    tied = [f"{_RS}-{'c' * 200}{i:05d}" for i in range(1200)]  # each pod's points name checkout
    await store.write_k8s_metric_points(tenant, [_pod_point(pod, base, replicaset=_RS, owner=_CHECKOUT) for pod in tied])
    await store.write_k8s_events(tenant, [_k8s_event("last", base + MINUTE, object_name=tied[-1])])
    workload = {"cluster": "prod", "namespace": "shop", "workload_kind": "deployment", "workload_name": "checkout"}
    events = await store.k8s_workload_events(tenant, K8sWorkloadEventQuery(**window, **workload))
    assert [(e.uid, e.via, e.by_name) for e in events] == [("last", "pod", False)]
    # k8s_metric_series: each of those pods' series, keyed by its long names
    series = await store.k8s_metric_series(tenant, K8sSeriesQuery(**window, limit=len(tied) + 1, step=HOUR))
    assert sorted(s.pod for s in series.series) == sorted([named[-1], *tied]) and not series.capped
    assert all(len(s.buckets) == 1 for s in series.series)
    # service_clusters: spans of each of those pods, by its uid (uid-<its name>)
    await store.write_spans(tenant, [
        _span("checkout", "op", base + MINUTE, resource=_unplaced(f"uid-{pod}")) for pod in tied
    ])
    clusters = await store.service_clusters(tenant, ServiceClusterQuery(services=["checkout"], **window))
    assert [(c.cluster, c.matched_by) for c in clusters] == [("prod", "pod_uid")]


# --- a k8s event's detail codes -----------------------------------------------------------------------------------


def _coded(event: K8sEvent, codes: list[str]) -> K8sEvent:
    """The event, with the codes of the fixed phrases its message held."""
    return K8sEvent(**{**event.model_dump(), "detail_codes": codes})


def _codes(events: list) -> list[tuple]:
    return [(e.uid, e.model_dump().get("detail_codes")) for e in events]


async def _both_reads(store, tenant: str, start: datetime) -> tuple[list, list]:
    """k8s_events, and k8s_workload_events of the checkout Deployment (its pod's events)."""
    window = {"start": start, "end": start + HOUR}
    plain = await store.k8s_events(tenant, K8sEventQuery(**window))
    workload = await store.k8s_workload_events(tenant, K8sWorkloadEventQuery(
        **window, cluster="prod", namespace="shop", workload_kind="deployment", workload_name="checkout",
    ))
    return plain, workload


async def test_k8s_events_keep_each_events_detail_codes(store):
    tenant, base = _tenant(), _base()
    await store.write_k8s_metric_points(tenant, [_pod_point(_POD, base, replicaset=_RS, owner=_CHECKOUT)])
    await store.write_k8s_events(tenant, [
        _coded(_k8s_event("two", base + MINUTE, reason="FailedScheduling", object_name=_POD),
               ["insufficient_memory", "insufficient_cpu"]),
        _coded(_k8s_event("none", base, object_name=_POD), []),
    ])
    plain, workload = await _both_reads(store, tenant, base)
    expected = [("two", ["insufficient_cpu", "insufficient_memory"]), ("none", [])]
    assert _codes(plain) == expected
    assert _codes(workload) == expected


async def test_k8s_event_detail_codes_are_the_newest_observations(store):
    tenant, base = _tenant(), _base()
    await store.write_k8s_metric_points(tenant, [_pod_point(_POD, base, replicaset=_RS, owner=_CHECKOUT)])
    one = {"reason": "FailedScheduling", "object_name": _POD, "count": 2}
    await store.write_k8s_events(tenant, [
        _coded(_k8s_event("moved", base, **one), ["insufficient_cpu"]),
        _coded(_k8s_event("moved", base + MINUTE, **one), ["insufficient_memory"]),
        # A tie at one time, count, type, reason, namespace, kind and name: the greater codes joined by ",".
        _coded(_k8s_event("fewer-first", base + 2 * MINUTE, **one), ["exceeded_quota"]),
        _coded(_k8s_event("fewer-first", base + 2 * MINUTE, **one), ["exceeded_quota", "insufficient_cpu"]),
        _coded(_k8s_event("more-first", base + 2 * MINUTE, **one), ["exceeded_quota", "insufficient_cpu"]),
        _coded(_k8s_event("more-first", base + 2 * MINUTE, **one), ["exceeded_quota"]),
    ])
    plain, workload = await _both_reads(store, tenant, base)
    expected = [
        ("more-first", ["exceeded_quota", "insufficient_cpu"]),
        ("fewer-first", ["exceeded_quota", "insufficient_cpu"]),
        ("moved", ["insufficient_memory"]),
    ]
    assert _codes(plain) == expected
    assert _codes(workload) == expected


# --- ops ----------------------------------------------------------------------------


async def test_retention_removes_what_expired(store):
    tenant = _tenant()
    now = datetime.now(timezone.utc)
    old = _span("svc", "op", now - timedelta(days=8))
    fresh = _span("svc", "op", now - timedelta(hours=1))
    await store.write_spans(tenant, [old, fresh])
    await store.write_logs(tenant, [
        LogRecord(timestamp=now - timedelta(days=31), service_name="svc", body="old"),
        LogRecord(timestamp=now - timedelta(minutes=5), service_name="svc", body="fresh"),
    ])
    await store.apply_retention(RetentionSettings(raw_days=7, log_days=30))

    assert await store.get_trace(tenant, old.trace_id) == []
    assert len(await store.get_trace(tenant, fresh.trace_id)) == 1
    assert [r.body for r in await store.search_logs(tenant, LogQuery())] == ["fresh"]


@pytest.mark.parametrize("days", [0, 1])
async def test_zero_days_keeps_telemetry_forever_and_one_keeps_a_day(store, days):
    """A setting of 0 keeps what it covers forever, as it does for the control-plane tables the same
    settings cover: nothing is removed, and every read reaches back to it. 1 keeps a day."""
    tenant, now = _tenant(), datetime.now(timezone.utc)
    old, fresh = now - timedelta(days=40), now - timedelta(minutes=10)  # fresh: inside the default last hour
    spans = {when: _span("svc", "op", when) for when in (old, fresh)}
    await store.write_spans(tenant, list(spans.values()))
    await store.write_metric_points(tenant, [
        MetricPoint(service_name="svc", operation_name="op", metric_name="m", timestamp=when, value=1.0)
        for when in (old, fresh)
    ])
    await store.write_logs(tenant, [LogRecord(timestamp=when, service_name="svc", body="log") for when in (old, fresh)])
    await store.apply_retention(RetentionSettings(
        raw_days=days, log_days=days, minute_rollup_days=days, hourly_rollup_days=days,
    ))

    kept = 1 if days == 0 else 0  # of the 40-day-old span, point and log
    around_old = {"service_name": "svc", "start": old - timedelta(days=1), "end": old + timedelta(days=1)}
    assert len(await store.get_trace(tenant, spans[old].trace_id)) == kept
    assert len(await store.get_trace(tenant, spans[fresh].trace_id)) == 1
    assert len(await store.find_spans(tenant, SpanQuery(**around_old), now=now)) == kept
    assert len(await store.search_logs(tenant, LogQuery(**around_old))) == kept
    assert len(await store.search_logs(tenant, LogQuery(service_name="svc"))) == 1
    points = await store.metric_series(tenant, "svc", "op", "m", old - HOUR, old + HOUR, HOUR, now=now)
    assert sum(bucket.count for bucket in points) == kept
    window = (await store.sli_window(tenant, [OperationKey("svc", "op")], old - HOUR, old + HOUR, now=now))
    assert window[OperationKey("svc", "op")].total == kept
    for horizon in (await store.span_retention_horizon(now=now), await store.sli_retention_horizon(now=now)):
        if days == 0:
            assert horizon is None
        else:  # the memory store's is where its pass cut, a moment after the test's now
            assert now - timedelta(days=1) <= horizon < now - timedelta(days=1) + MINUTE


@pytest.mark.parametrize("days", [0, 1])
async def test_a_store_keeping_everything_reads_the_last_hour_in_minutes(store, days):
    """Minutes are read as far back as they're kept, up to 7 days. A setting of 0 keeps them forever, so
    the last hour of SLIs and metric points reads in minutes there, as it does at 1 day."""
    tenant, now = _tenant(), datetime.now(timezone.utc)
    when, key = now - 10 * MINUTE, OperationKey("svc", "op")
    await store.write_spans(tenant, [_span("svc", "op", when)])
    await store.write_metric_points(tenant, [
        MetricPoint(service_name="svc", operation_name="op", metric_name="m", timestamp=when, value=1.0),
    ])
    await store.apply_retention(RetentionSettings(raw_days=days, log_days=days, minute_rollup_days=days))

    series = (await store.sli_series(tenant, [key], now - HOUR, now, MINUTE, now=now))[key]
    assert (series.resolution, series.step) == (MINUTE, MINUTE)
    assert sum(bucket.total for bucket in series.buckets) == 1
    points = await store.metric_series(tenant, "svc", "op", "m", now - HOUR, now, MINUTE, now=now)
    assert [bucket.start for bucket in points] == [floor_to(when, MINUTE)]


async def test_delete_tenant_removes_only_that_tenant(store):
    tenant_a, tenant_b, base = _tenant(), _tenant(), _base()
    span_a, span_b = (_span("svc", "op", base, resource=_pod(deployment="svc")) for _ in range(2))
    await store.write_spans(tenant_a, [span_a])
    await store.write_spans(tenant_b, [span_b])
    for tenant in (tenant_a, tenant_b):
        await store.write_k8s_metric_points(tenant, [_k8s_point("app", base, 1.0)])
        await store.write_k8s_events(tenant, [_k8s_event("u1", base)])
    await store.delete_tenant(tenant_a)
    assert await store.get_trace(tenant_a, span_a.trace_id) == []
    assert len(await store.get_trace(tenant_b, span_b.trace_id)) == 1
    k8s = K8sMetricQuery(start=base, end=base + HOUR)
    assert (await store.k8s_metric_values(tenant_a, k8s)).values == []
    assert len((await store.k8s_metric_values(tenant_b, k8s)).values) == 1
    events = K8sEventQuery(start=base, end=base + HOUR)
    assert await store.k8s_events(tenant_a, events) == []
    assert len(await store.k8s_events(tenant_b, events)) == 1
    assert await store.service_workloads(tenant_a, base - HOUR) == []
    assert len(await store.service_workloads(tenant_b, base - HOUR)) == 1


async def test_health_reports_ok(store):
    health = await store.health()
    assert health.ok and health.backend == store.name


# --- outages ----------------------------------------------------------------------


async def test_an_unavailable_store_raises_instead_of_answering_empty():
    memory = MemoryTelemetryStore()
    memory.available = False

    class _NoPool:
        pool = None

    postgres = PostgresTelemetryStore(_NoPool(), build_index=False)
    base = _base()
    for store in (memory, postgres):
        with pytest.raises(TelemetryStoreUnavailableError):
            await store.sli_series("t", [OperationKey("svc", "op")], base, base + MINUTE, MINUTE)
        with pytest.raises(TelemetryStoreUnavailableError):
            await store.write_spans("t", [_span("svc", "op", base)])
        with pytest.raises(TelemetryStoreUnavailableError):
            await store.history_start("t")
        with pytest.raises(TelemetryStoreUnavailableError):
            await store.write_k8s_metric_points("t", [_k8s_point("app", base, 1.0)])
        with pytest.raises(TelemetryStoreUnavailableError):
            await store.k8s_metric_values("t", K8sMetricQuery(start=base, end=base + HOUR))
        with pytest.raises(TelemetryStoreUnavailableError):
            await store.write_k8s_events("t", [_k8s_event("u1", base)])
        with pytest.raises(TelemetryStoreUnavailableError):
            await store.k8s_events("t", K8sEventQuery(start=base, end=base + HOUR))
        with pytest.raises(TelemetryStoreUnavailableError):
            await store.service_workloads("t", base)
        assert not (await store.health()).ok


async def test_postgres_with_a_closed_pool_is_unavailable(_containers):
    import asyncpg

    url = _containers["database_url"].replace("postgresql+psycopg2://", "postgresql://")
    pool = await asyncpg.create_pool(url, min_size=1, max_size=1)
    await pool.close()

    class _Closed:
        pass

    closed = _Closed()
    closed.pool = pool
    store = PostgresTelemetryStore(closed, build_index=False)
    with pytest.raises(TelemetryStoreUnavailableError):
        await store.get_trace("t", "x")


# --- every store agrees ---------------------------------------------------------------


async def test_every_store_returns_identical_series_and_windows(_pg_storage, clickhouse_store):
    tenant, base = _tenant(), _base()
    spans = [
        _span("svc", f"op{i % 3}", base + timedelta(seconds=7 * i), 3.0 + (i * 37) % 900,
              error=(i % 11 == 0), weight=1.0 + (i % 4))
        for i in range(120)
    ]
    stores = (MemoryTelemetryStore(), PostgresTelemetryStore(_pg_storage, build_index=False), clickhouse_store)
    keys = [OperationKey("svc", "op0"), OperationKey("svc", "op1"), OperationKey("svc", None)]
    series, windows = [], []
    for store in stores:
        await store.write_spans(tenant, spans)
        series.append(await store.sli_series(
            tenant, keys, base, base + timedelta(minutes=15), timedelta(minutes=5), with_p50=True, with_latency=True,
        ))
        windows.append(await store.sli_window(
            tenant, keys, base + timedelta(minutes=3), base + timedelta(minutes=12), with_p50=True, with_latency=True,
        ))
    assert series[0] == series[1] == series[2]
    assert windows[0] == windows[1] == windows[2]
    assert series[0][keys[2]].buckets[0].latency and windows[0][keys[2]].latency  # the histograms were compared


@pytest.mark.parametrize(("resolution", "spacing", "length", "step"), [
    (MINUTE, timedelta(seconds=7), 15 * MINUTE, 5 * MINUTE),
    (HOUR, timedelta(seconds=59), 2 * HOUR, HOUR),
], ids=["minutes", "hours"])
async def test_every_store_returns_identical_breakdowns(_pg_storage, clickhouse_store, resolution, spacing, length, step):
    """Ranked, folded and counted alike: ClickHouse ranks and folds in its query, the others in Python. In
    minutes and in hours (ClickHouse's other rollup), from a start on the hour, for a whole service and an
    operation, by every rank. op4 only calls out, heavily enough to lead every rank if a served service
    counted it; op1 has a 304 ms request, in a 300 ms threshold's own bucket, heavy enough to lead the slow
    rank if that bucket counted as slow."""
    tenant, base, now = _tenant(), _base(), datetime.now(timezone.utc)
    spans = [
        _span("svc", f"op{i % 5}", base + spacing * i, 3.0 + (i * 37) % 900, error=(i % 11 == 0),
              weight=10.0 if i % 5 == 4 else 1.0 + (i % 4), kind="CLIENT" if i % 5 == 4 else "SERVER")
        for i in range(120)
    ] + [_span("svc", "op1", base + spacing * 61, 304.0, weight=50.0, kind="SERVER")]
    stores = (MemoryTelemetryStore(), PostgresTelemetryStore(_pg_storage, build_index=False), clickhouse_store)
    for store in stores:
        await store.write_spans(tenant, spans)
    for key in (OperationKey("svc", None), OperationKey("svc", "op1")):
        for rank in RANKS:
            for all_spans in (False, True):
                breakdowns = [
                    await store.sli_breakdown(
                        tenant, key, base, base + length, step, resolution=resolution,
                        rank=rank, max_operations=2, all_spans=all_spans, now=now,
                    )
                    for store in stores
                ]
                assert breakdowns[0] == breakdowns[1] == breakdowns[2], (key, rank.by, all_spans)
                assert breakdowns[0].series.resolution == resolution
    assert breakdowns[0].operations[0].buckets[0].latency  # the histograms were compared
    assert len(breakdowns[0].series.buckets) == (3 if resolution == MINUTE else 2)
    assert all(bucket.total > 0 for bucket in breakdowns[0].series.buckets)  # each with spans in it


async def test_every_store_finds_and_counts_the_same_spans(_pg_storage, clickhouse_store):
    """By every filter and both orders, alike: ClickHouse from its materialized columns, in two reads to find
    them, the others from the span itself. Some spans end at the same moment, so the ties are compared too;
    and counted by status, as many spans of as much weight under the same codes."""
    tenant, base, prefix = _tenant(), _base(), uuid.uuid4().hex[:12]
    kinds = ("SERVER", "CLIENT", "INTERNAL", "CONSUMER", "PRODUCER")
    spans = [
        _span(f"svc{i % 2}", f"op{i % 3}", base + timedelta(seconds=7 * (i // 2)), 3.0 + (i * 37) % 900, error=(i % 4 == 0),
              weight=(0.0, 1.0, 2.5)[i % 3], kind=kinds[i % 5], parent="" if i % 7 else "p", **_ids_by(i % 9, i, prefix),
              attributes=STATUS_CASES[i % len(STATUS_CASES)][0])
        for i in range(150)
    ]
    stores = (MemoryTelemetryStore(), PostgresTelemetryStore(_pg_storage, build_index=False), clickhouse_store)
    for store in stores:
        await store.write_spans(tenant, spans)
    window = {"start": base, "end": base + timedelta(minutes=10), "limit": 40}
    queries = [
        SpanQuery(**window),
        SpanQuery(service_name="svc0", errors_only=True, **window),
        SpanQuery(service_name="svc1", entry_only=True, weighted_only=True, **window),
        SpanQuery(service_name="svc0", operation_name="op1", over_bucket=SLOW_OVER, **window),
        SpanQuery(service_name="svc1", operation_name="op2", entry_only=True, min_duration_ms=100.0, **window),
    ]
    for query in queries:
        for order in SpanOrder:
            asked = query.model_copy(update={"order": order})
            found = [
                [(s.trace_id, s.span_id, s.end_time, s.duration_ms, s.sample_weight) for s in await store.find_spans(tenant, asked)]
                for store in stores
            ]
            assert found[0] and found[0] == found[1] == found[2], asked
        counts = [await store.count_spans(tenant, query, by=SpanGroupBy.STATUS) for store in stores]
        assert counts[0].groups and counts[0] == counts[1] == counts[2], query


async def test_hourly_buckets_sum_to_the_window_over_the_same_span(store):
    """The SLO page's budget curve sums buckets for its past points and reads a window for
    the point as of now: on every store the two must meet, across the minute horizon."""
    tenant, now = _tenant(), datetime.now(timezone.utc)
    key = OperationKey("checkout", "POST /pay")
    await store.write_spans(tenant, [
        _span("checkout", "POST /pay", now - timedelta(days=20), weight=100.0),
        _span("checkout", "POST /pay", now - timedelta(days=20), error=True, weight=4.0),
        _span("checkout", "POST /pay", now - timedelta(days=3), weight=50.0),
        _span("checkout", "POST /pay", now - timedelta(hours=2), error=True, weight=6.0),
        _span("checkout", "POST /pay", now - timedelta(minutes=2), weight=10.0),
    ])
    start = now - timedelta(days=30)

    series = (await store.sli_series(tenant, [key], start, now, timedelta(hours=6)))[key]
    window = (await store.sli_window(tenant, [key], start, now))[key]

    assert series.step == timedelta(hours=6)
    assert sum(b.total for b in series.buckets) == pytest.approx(170.0)
    assert sum(b.errors for b in series.buckets) == pytest.approx(10.0)
    assert (window.total, window.errors) == (pytest.approx(170.0), pytest.approx(10.0))


async def test_hourly_slow_weight_sums_to_the_window_over_the_same_span(store):
    """The same meeting point as above for a latency SLO: its past points add up the slow
    weight of hourly histograms, and the point as of now reads it from one window."""
    tenant, now = _tenant(), datetime.now(timezone.utc)
    key = OperationKey("checkout", "POST /pay")
    await store.write_spans(tenant, [
        _span("checkout", "POST /pay", now - timedelta(days=20), 100.0, weight=100.0),
        _span("checkout", "POST /pay", now - timedelta(days=20), 1000.0, weight=4.0),
        _span("checkout", "POST /pay", now - timedelta(days=3), 1000.0, weight=50.0),
        _span("checkout", "POST /pay", now - timedelta(hours=2), 100.0, weight=6.0),
        _span("checkout", "POST /pay", now - timedelta(minutes=2), 1000.0, weight=10.0),
    ])
    start = now - timedelta(days=30)

    series = (await store.sli_series(tenant, [key], start, now, timedelta(hours=6), with_latency=True))[key]
    window = (await store.sli_window(tenant, [key], start, now, with_latency=True))[key]

    assert sum(histogram.weight_above(b.latency, 500.0) for b in series.buckets) == pytest.approx(64.0)
    assert histogram.weight_above(window.latency, 500.0) == pytest.approx(64.0)
    assert sum(sum(b.latency.values()) for b in series.buckets) == pytest.approx(170.0)


async def test_sli_window_start_is_where_a_window_starts_without_reading(store):
    """The SLO page says how far back the store holds (covered_from) from this, with no
    query per request: on every store it must be what ``sli_window`` reports."""
    tenant, now = _tenant(), datetime.now(timezone.utc)
    key = OperationKey("checkout", "POST /pay")
    await store.write_spans(tenant, [_span("checkout", "POST /pay", now - timedelta(minutes=2), weight=10.0)])
    start = now - timedelta(days=30)

    assert await store.sli_window_start(start, now) == (await store.sli_window(tenant, [key], start, now))[key].start

    await store.apply_retention(RetentionSettings(raw_days=1, log_days=1, minute_rollup_days=1, hourly_rollup_days=1))

    assert await store.sli_window_start(start, now) == (await store.sli_window(tenant, [key], start, now))[key].start


async def test_sli_inside_takes_only_whole_minutes_inside_the_span(store):
    tenant, key = _tenant(), OperationKey("checkout", "POST /pay")
    minute = _base() + timedelta(minutes=10)
    await store.write_spans(tenant, [
        _span("checkout", "POST /pay", minute + timedelta(seconds=10), weight=7.0, error=True),  # before it starts
        _span("checkout", "POST /pay", minute + timedelta(minutes=1, seconds=10), weight=100.0, error=True),
        _span("checkout", "POST /pay", minute + timedelta(minutes=2, seconds=5), weight=1000.0),
        _span("checkout", "POST /pay", minute + timedelta(minutes=3, seconds=50), weight=11.0, error=True),  # after it ends
    ])

    found = await store.sli_inside(tenant, [key], minute + timedelta(seconds=30), minute + timedelta(minutes=3, seconds=30))

    assert [(b.start, b.total, b.errors) for b in found[key]] == [
        (minute + timedelta(minutes=1), 100.0, 100.0),
        (minute + timedelta(minutes=2), 1000.0, 0.0),
    ]


async def test_sli_inside_carries_each_whole_minutes_latency(store):
    tenant, key = _tenant(), OperationKey("checkout", "POST /pay")
    minute = _base() + timedelta(minutes=10)
    await store.write_spans(tenant, [
        _span("checkout", "POST /pay", minute + timedelta(seconds=10), 5000.0, weight=7.0),  # before it starts
        _span("checkout", "POST /pay", minute + timedelta(minutes=1, seconds=10), 1000.0, weight=100.0),
        _span("checkout", "POST /pay", minute + timedelta(minutes=2, seconds=5), 100.0, weight=1000.0),
    ])

    found = await store.sli_inside(
        tenant, [key], minute + timedelta(seconds=30), minute + timedelta(minutes=3), with_latency=True,
    )

    assert [(b.start, b.latency) for b in found[key]] == [
        (minute + timedelta(minutes=1), {histogram.bucket_index(1000.0): 100.0}),
        (minute + timedelta(minutes=2), {histogram.bucket_index(100.0): 1000.0}),
    ]


async def test_sli_inside_keeps_minutes_past_the_default_seven_days(store):
    """sli_window turns to whole hours past 7 days; a correction can't subtract an hour for its minutes."""
    tenant, key = _tenant(), OperationKey("checkout", "POST /pay")
    hour = floor_to(datetime.now(timezone.utc) - timedelta(days=10), HOUR)
    await store.write_spans(tenant, [
        _span("checkout", "POST /pay", hour + timedelta(minutes=5), weight=1000.0),
        _span("checkout", "POST /pay", hour + timedelta(minutes=50), weight=50.0, error=True),
    ])

    found = await store.sli_inside(tenant, [key], hour, hour + timedelta(minutes=10))

    assert [(b.start, b.total, b.errors) for b in found[key]] == [(hour + timedelta(minutes=5), 1000.0, 0.0)]


async def test_sli_inside_of_a_span_with_no_whole_minute_is_empty(store):
    tenant, key = _tenant(), OperationKey("checkout", "POST /pay")
    minute = _base()
    await store.write_spans(tenant, [_span("checkout", "POST /pay", minute + timedelta(seconds=30), weight=5.0)])

    found = await store.sli_inside(tenant, [key], minute + timedelta(seconds=10), minute + timedelta(seconds=50))

    assert found == {key: []}


async def test_sli_inside_past_the_minutes_held_takes_only_whole_hours(_clickhouse_for_test):
    """Only ClickHouse drops minutes before hours. A correction over the part it lost removes
    the whole hours inside it and nothing else."""
    store = _clickhouse_for_test
    await store.apply_retention(RetentionSettings(minute_rollup_days=2))
    tenant, key = _tenant(), OperationKey("checkout", "POST /pay")
    hour = floor_to(datetime.now(timezone.utc) - timedelta(days=5), HOUR)
    await store.write_spans(tenant, [
        _span("checkout", "POST /pay", hour - timedelta(minutes=10), weight=7.0),  # part of an earlier hour
        _span("checkout", "POST /pay", hour + timedelta(minutes=5), weight=100.0),
        _span("checkout", "POST /pay", hour + timedelta(minutes=55), weight=200.0),
        _span("checkout", "POST /pay", hour + timedelta(hours=1, minutes=5), weight=11.0),  # part of a later hour
    ])

    found = await store.sli_inside(tenant, [key], hour - timedelta(minutes=30), hour + timedelta(hours=1, minutes=30))

    assert [(b.start, b.total) for b in found[key]] == [(hour, 300.0)]


@pytest.fixture
def measured_on(store):
    """``store`` behind the proxy the SLO reads go through, for this test."""
    previous = telemetry_store.backend
    telemetry_store.set_backend(store)
    yield store
    telemetry_store.set_backend(previous)


async def test_an_old_short_correction_removes_only_its_own_minutes_on_every_store(measured_on):
    """A 10-minute correction 10 days ago: its good requests go, the errors later that hour stay."""
    now = datetime.now(timezone.utc)
    hour = floor_to(now - timedelta(days=10), HOUR)
    service = f"svc-{uuid.uuid4().hex[:8]}"
    await measured_on.write_spans(get_tenant_id(), [
        _span(service, "POST /pay", now - timedelta(days=2), weight=100_000.0),
        _span(service, "POST /pay", hour + timedelta(minutes=5), weight=1000.0),
        _span(service, "POST /pay", hour + timedelta(minutes=50), weight=50.0, error=True),
    ])
    slo = SloDefinition(
        id=str(uuid.uuid4()), name="n", service_name=service, operation_name="POST /pay",
        slo_type=SloType.AVAILABILITY, target=0.999,
    )
    await storage.save_slo(slo)
    await storage.create_correction_window(CorrectionWindow(
        id=str(uuid.uuid4()), slo_id=slo.id, start=hour, end=hour + timedelta(minutes=10), reason="planned",
    ))

    budget = (await measure_slos(get_tenant_id(), [slo], now))[slo.id].budget
    history = await budget_history(get_tenant_id(), slo, now)

    expected = round(1 - (50 / 100_050) / 0.001, 4)
    assert budget.budget_remaining == history.points[-1].budget_remaining == expected
    late = [p for p in history.points[:-1] if p.at > now - timedelta(days=1)]
    assert late and all(p.budget_remaining == expected for p in late)


# A store that began at 23 past an hour, 2 days ago. Each case: whether 20 failed requests that ended at 10 past come in
# late, and a correction's start and end in minutes after that hour began.
CORRECTIONS_ACROSS_THE_START = {
    "over the late failures and the start": (True, -30, 90),
    "ending before the start": (True, -30, 20),
    "in the first hour, nothing late": (False, 0, 50),
}


@pytest.mark.parametrize(
    "late,starts,ends", CORRECTIONS_ACROSS_THE_START.values(), ids=CORRECTIONS_ACROSS_THE_START.keys(),
)
async def test_a_correction_takes_out_only_what_each_budget_counted_across_the_stores_start(
    measured_on, monkeypatch, late, starts, ends,
):
    """A 30-day budget is read in hours, so it counts the late failures from the start of the hour the store began in;
    a 3-day one is read in minutes, from the store's start, and never counts them. A correction over them takes them
    out of the one that counted them, and out of nothing else, as it does on Postgres, which keeps no start and counts
    them in both. Either way each budget is 10,000 good requests a day ago: the 100 good ones at 40 past are under the
    correction, but where it ends before the store began. Each window by the hour adds up to its budget."""
    now = datetime.now(timezone.utc)
    hour = floor_to(now, HOUR) - timedelta(days=2)
    if hasattr(measured_on, "_started_at"):
        monkeypatch.setattr(measured_on, "_started_at", hour + timedelta(minutes=23, seconds=10))
    service = f"svc-{uuid.uuid4().hex[:8]}"
    await measured_on.write_spans(get_tenant_id(), [
        _span(service, "POST /pay", hour + timedelta(minutes=40), weight=100.0),
        _span(service, "POST /pay", now - timedelta(days=1), weight=10_000.0),
        *([_span(service, "POST /pay", hour + timedelta(minutes=10), error=True, weight=20.0)] if late else []),
    ])
    slos = [
        SloDefinition(
            id=str(uuid.uuid4()), name="n", service_name=service, operation_name="POST /pay",
            slo_type=SloType.AVAILABILITY, target=0.999, window_days=days,
        )
        for days in (30, 3)
    ]
    for slo in slos:
        await storage.save_slo(slo)
        await storage.create_correction_window(CorrectionWindow(
            id=str(uuid.uuid4()), slo_id=slo.id, start=hour + timedelta(minutes=starts),
            end=hour + timedelta(minutes=ends), reason="moved stores",
        ))

    measured = await measure_slos(get_tenant_id(), slos, now)
    hours = await hourly_counts(get_tenant_id(), slos, now)

    good = 10_000.0 if ends > 40 else 10_100.0
    for slo in slos:
        budget = measured[slo.id].budget
        assert (budget.total, budget.bad) == (good, 0.0), slo.window_days
        assert (sum(c.total for c in hours[slo.id]), sum(c.bad for c in hours[slo.id])) == (good, 0.0), slo.window_days


async def test_a_point_cut_short_is_over_whats_held_on_every_store(measured_on):
    """Retention under the SLO's window: figures over what's held, each marked."""
    now = datetime.now(timezone.utc)
    service = f"svc-{uuid.uuid4().hex[:8]}"
    spans = [_span(service, "POST /pay", now - timedelta(hours=h), weight=1000.0) for h in range(1, 60)]
    await measured_on.write_spans(get_tenant_id(), spans)
    await measured_on.apply_retention(
        RetentionSettings(raw_days=3, log_days=3, minute_rollup_days=3, hourly_rollup_days=3),
    )
    slo = SloDefinition(
        id=str(uuid.uuid4()), name="n", service_name=service, operation_name="POST /pay",
        slo_type=SloType.AVAILABILITY, target=0.999, window_days=7,
    )
    await storage.save_slo(slo)

    history = await budget_history(get_tenant_id(), slo, now)

    assert history.covered_from is not None
    assert all(p.partial for p in history.points)
    recent = [p for p in history.points[:-1] if p.at > now - timedelta(days=1)]
    assert recent and all(p.budget_remaining == 1.0 for p in recent)
    assert history.points[-1].budget_remaining == 1.0


@pytest.mark.parametrize("store", ["clickhouse"], indirect=True)
async def test_on_clickhouse_a_counts_only_read_selects_no_histograms(store, monkeypatch):
    """Counting and p99 agree either way, so only the query itself shows this. It's what keeps a long
    read within a small process's memory."""
    tenant, now = _tenant(), datetime.now(timezone.utc)
    key = OperationKey("svc", "op")
    await store.write_spans(tenant, [_span("svc", "op", now - timedelta(hours=2))])
    sent: list[str] = []
    real = store._query

    async def query(sql, *args, **kwargs):
        sent.append(sql)
        return await real(sql, *args, **kwargs)

    monkeypatch.setattr(store, "_query", query)

    for start in (now - timedelta(days=1), now - timedelta(days=30)):  # minutes and hours
        await store.sli_series(tenant, [key], start, now, HOUR, with_p99=False)
        await store.sli_window(tenant, [key], start, now, with_p99=False)
    assert len([sql for sql in sent if "sli_entry_ops" not in sql]) == 4
    assert not [sql for sql in sent if "latency_buckets" in sql]

    sent.clear()
    await store.sli_series(tenant, [key], now - timedelta(days=1), now, HOUR)
    await store.sli_window(tenant, [key], now - timedelta(days=1), now)
    assert all("latency_buckets" in sql for sql in sent if "sli_entry_ops" not in sql)  # the check can tell


@pytest.mark.parametrize("store", ["clickhouse"], indirect=True)
async def test_on_clickhouse_an_availability_proposals_counts_select_no_histograms(store, monkeypatch):
    """14 days of histograms, for a p99 nobody reads, cost about four times the counts."""
    tenant, now = _tenant(), datetime.now(timezone.utc)
    key = OperationKey("svc", "op")
    await store.write_spans(tenant, [_span("svc", "op", now - timedelta(hours=2), error=True), _span("svc", "op", now - timedelta(hours=2))])
    sent: list[str] = []
    real = store._query

    async def query(sql, *args, **kwargs):
        sent.append(sql)
        return await real(sql, *args, **kwargs)

    monkeypatch.setattr(store, "_query", query)
    original = telemetry_store.backend
    telemetry_store.set_backend(store)
    try:
        window = (await baseline_counts(tenant, [key], now))[key]
    finally:
        telemetry_store.set_backend(original)

    assert (window.total, window.errors) == (2.0, 1.0)
    assert sent
    assert not [sql for sql in sent if "latency_buckets" in sql or "sumMap" in sql]


async def test_last_bucket_is_what_a_series_has_as_its_last_with_requests(store):
    tenant, now = _tenant(), datetime.now(timezone.utc)
    await store.write_spans(tenant, [
        _span("svc", "old", now - timedelta(days=20)),
        _span("svc", "old", now - timedelta(days=12)),
        _span("svc", "new", now - timedelta(hours=30)),
        _span("svc", "new", now - timedelta(minutes=2)),
        _span("other", "new", now - timedelta(hours=2)),
    ])
    old, new, wide, other, unknown = (
        OperationKey("svc", "old"), OperationKey("svc", "new"), OperationKey("svc", None), OperationKey("other", "new"), OperationKey("svc", "never"),
    )
    keys = [old, new, wide, other, unknown]

    for start, end in (
        (now - timedelta(days=90), now),
        (now - timedelta(days=3), now),  # recent enough for minutes, on a store that keeps them
        (now - timedelta(days=90), now - timedelta(days=15)),  # a past range: what came after isn't counted
        (now - timedelta(minutes=1), now),  # nothing in it
    ):
        found = await store.sli_last_bucket(tenant, keys, start, end, HOUR)
        series = await store.sli_series(tenant, keys, start, end, HOUR, with_p99=False)
        expected = {
            key: max((b.start for b in series[key].buckets if b.total > 0), default=None) for key in keys
        }
        assert found == expected, (start, end)

    assert (await store.sli_last_bucket(tenant, keys, now - timedelta(days=90), now, HOUR))[wide] == floor_to(now - timedelta(minutes=2), HOUR)
    assert (await store.sli_last_bucket(_tenant(), [new], now - timedelta(days=90), now, HOUR))[new] is None
    assert await store.sli_last_bucket(tenant, [], now - timedelta(days=1), now, HOUR) == {}


async def test_a_forecast_rolls_at_what_retention_leaves(store, measured_on):
    """A 30-day SLO on a store holding 7 days: hours it deleted aren't hours that leave nothing behind.
    A burst 4 days ago, then 1.1: read 69 h, really gone in about 8."""
    service, now = f"svc-{uuid.uuid4().hex[:8]}", datetime.now(timezone.utc)
    await storage.save_service(Service(name=service, first_seen=now - timedelta(days=60), last_seen=now))
    allowed = 0.01
    spans = []
    for h in range(1, 7 * 24):
        burn = 1.1 if h <= 72 else (41.0 if 90 <= h < 92 else 0.0)
        at = now - timedelta(hours=h) + timedelta(minutes=30)
        spans.append(_span(service, "op", at, weight=2_000.0 * (1 - burn * allowed)))
        if burn:
            spans.append(_span(service, "op", at, weight=2_000.0 * burn * allowed, error=True))
    await store.write_spans(get_tenant_id(), spans)
    await store.apply_retention(RetentionSettings(raw_days=7, log_days=30, minute_rollup_days=7, hourly_rollup_days=7))
    slo = SloDefinition(id=str(uuid.uuid4()), name="n", service_name=service, operation_name="op", slo_type=SloType.AVAILABILITY, target=0.99)
    await storage.save_slo(slo)

    horizon = await store.sli_retention_horizon()
    leaving = (await hourly_counts(get_tenant_id(), [slo], now))[slo.id]
    budget = (await measure_slos(get_tenant_id(), [slo], now))[slo.id].budget

    assert horizon == pytest.approx(now - timedelta(days=7), abs=timedelta(minutes=5))
    assert 7 * 24 - 1 <= len(leaving) <= 7 * 24 + 1
    assert budget.firing_alert
    assert 0.0 < budget.budget_remaining < 0.2
    # Nothing bad leaves first, only clean hours: a budget of 168 hours' worth at 1.1 an hour.
    assert budget.exhaustion_hours == pytest.approx(budget.budget_remaining * 7 * 24 / 1.1, abs=2.0)


async def test_a_young_store_keeps_its_empty_hours(store, measured_on, monkeypatch):
    """It deleted nothing, so its window is still growing: nothing leaves yet, and that's true."""
    service, now = f"svc-{uuid.uuid4().hex[:8]}", datetime.now(timezone.utc)
    await store.write_spans(get_tenant_id(), [_span(service, "op", now - timedelta(hours=h)) for h in range(1, 48)])
    began = now - timedelta(days=3)
    if hasattr(store, "_started_at"):
        monkeypatch.setattr(store, "_started_at", began)
    slo = SloDefinition(id=str(uuid.uuid4()), name="n", service_name=service, operation_name="op", slo_type=SloType.AVAILABILITY, target=0.99)
    await storage.save_slo(slo)

    horizon = await store.sli_retention_horizon()
    leaving = (await hourly_counts(get_tenant_id(), [slo], now))[slo.id]

    assert horizon is None or horizon < now - timedelta(days=30)
    assert 30 * 24 <= len(leaving) <= 30 * 24 + 1
    assert sum(c.total for c in leaving) == 47.0


async def test_first_request_is_each_keys_own_first_minute(store):
    tenant, now = _tenant(), datetime.now(timezone.utc)
    await store.write_spans(tenant, [
        _span("svc", "old", now - timedelta(days=5)),
        _span("svc", "new", now - timedelta(minutes=3)),
        _span("svc", "new", now - timedelta(minutes=2)),
        _span("other", "new", now - timedelta(hours=2)),
    ])
    old, new, wide, other = (
        OperationKey("svc", "old"), OperationKey("svc", "new"), OperationKey("svc", None), OperationKey("other", "new"),
    )
    unknown = OperationKey("svc", "never")

    found = await store.sli_first_request(tenant, [old, new, wide, other, unknown], now - timedelta(days=90), now)

    assert found[new] == floor_to(now - timedelta(minutes=3), MINUTE)
    assert found[other] == floor_to(now - timedelta(hours=2), MINUTE)
    assert floor_to(now - timedelta(days=5), HOUR) <= found[old] <= floor_to(now - timedelta(days=5), MINUTE)
    assert found[wide] == found[old]
    assert found[unknown] is None


async def test_first_request_stays_inside_the_range_it_is_asked(store):
    tenant, now = _tenant(), datetime.now(timezone.utc)
    key = OperationKey("svc", "op")
    await store.write_spans(tenant, [_span("svc", "op", now - timedelta(hours=5)), _span("svc", "op", now - timedelta(hours=2))])

    later = await store.sli_first_request(tenant, [key], now - timedelta(hours=3), now)
    before = await store.sli_first_request(tenant, [key], now - timedelta(days=1), now - timedelta(hours=4))
    other_tenant = await store.sli_first_request(_tenant(), [key], now - timedelta(days=1), now)

    assert later[key] == floor_to(now - timedelta(hours=2), MINUTE)
    assert before[key] == floor_to(now - timedelta(hours=5), MINUTE)
    assert other_tenant[key] is None


async def test_keys_of_one_service_read_alone_and_with_the_whole_service(store):
    """An operation's key and its whole service's in one call: neither takes from the other."""
    tenant, now = _tenant(), datetime.now(timezone.utc)
    base = floor_to(now - timedelta(hours=2), HOUR)
    await store.write_spans(tenant, [
        _span("svc", "a", base + timedelta(minutes=1), weight=10.0),
        _span("svc", "b", base + timedelta(minutes=1), weight=20.0, error=True),
        _span("svc", "c", base + timedelta(minutes=2), weight=30.0),
        _span("two", "a", base + timedelta(minutes=1), weight=40.0),
        _span("two", "z", base + timedelta(minutes=1), weight=50.0),
    ])
    wide, a, two_a = OperationKey("svc", None), OperationKey("svc", "a"), OperationKey("two", "a")

    series = await store.sli_series(tenant, [wide, a, two_a], base, base + HOUR, HOUR)
    window = await store.sli_window(tenant, [wide, a, two_a], base, base + HOUR)

    for read in ((series[k].buckets[0] for k in (wide, a, two_a)), (window[k] for k in (wide, a, two_a))):
        assert [(b.total, b.errors) for b in read] == [(60.0, 20.0), (10.0, 0.0), (40.0, 0.0)]
    assert series[wide].buckets[0].latency_p99_ms is not None


def _rows_read(monkeypatch, store) -> list[int]:
    """How many rows each ClickHouse query of ``store`` brought back."""
    rows: list[int] = []
    real = store._query

    async def counted(sql, params, **settings):
        found = await real(sql, params, **settings)
        rows.append(len(found))
        return found

    monkeypatch.setattr(store, "_query", counted)
    return rows


async def test_an_operation_key_reads_only_its_operation(_clickhouse_for_test, monkeypatch):
    """The reader refuses a result over 100,000 rows: other operations must not count towards it."""
    store, tenant = _clickhouse_for_test, _tenant()
    base = floor_to(datetime.now(timezone.utc) - timedelta(hours=2), HOUR)
    await store.write_spans(tenant, [
        _span("svc", f"op{i}", base + timedelta(minutes=m, seconds=20), kind="SERVER") for i in range(12) for m in range(60)
    ])
    rows = _rows_read(monkeypatch, store)
    key = OperationKey("svc", "op3")

    found = await store.sli_inside(tenant, [key], base, base + HOUR)
    series = await store.sli_series(tenant, [key], base, base + HOUR, MINUTE)

    assert len(found[key]) == 60 and sum(b.total for b in found[key]) == 60.0
    assert sum(b.total for b in series[key].buckets) == 60.0
    assert rows == [60, 1, 60, 1]  # each read, and which of its keys have entry spans


async def test_a_whole_service_key_is_one_row_per_bucket(_clickhouse_for_test, monkeypatch):
    store, tenant = _clickhouse_for_test, _tenant()
    base = floor_to(datetime.now(timezone.utc) - timedelta(hours=2), HOUR)
    await store.write_spans(tenant, [
        _span("svc", f"op{i}", base + timedelta(minutes=m, seconds=20), kind="SERVER") for i in range(12) for m in range(60)
    ])
    rows = _rows_read(monkeypatch, store)
    key = OperationKey("svc", None)

    series = await store.sli_series(tenant, [key], base, base + HOUR, MINUTE)

    assert sum(b.total for b in series[key].buckets) == 720.0
    assert rows == [60, 1]  # the read, and whether the service has entry spans


async def test_a_breakdown_folds_operations_in_the_query(_clickhouse_for_test, monkeypatch):
    """60 operations come back as 51 rows a bucket, the 50 named and the others: the reader's limit on rows
    is about the buckets read, not how many operations a service has."""
    store, tenant = _clickhouse_for_test, _tenant()
    base = floor_to(datetime.now(timezone.utc) - timedelta(hours=2), HOUR)
    await store.write_spans(tenant, [
        _span("svc", f"op{i:02d}", base + timedelta(minutes=m, seconds=20), kind="SERVER") for i in range(60) for m in range(3)
    ])
    rows = _rows_read(monkeypatch, store)

    breakdown = await store.sli_breakdown(
        tenant, OperationKey("svc", None), base, base + 3 * MINUTE, MINUTE, resolution=MINUTE, rank=SliRank(by="total"),
        now=datetime.now(timezone.utc),
    )

    assert [row.operation for row in breakdown.operations] == [f"op{i:02d}" for i in range(50)]  # all tied: by name
    assert breakdown.other_operations == 10 and [b.total for b in breakdown.others.buckets] == [10.0] * 3
    assert rows == [1, 51 * 3]  # whether the service has entry spans, then the breakdown


async def test_a_cut_short_point_counts_the_same_on_every_store(measured_on):
    """Spans in the hour retention cuts through stay on some stores for a while: none counts them."""
    now = datetime.now(timezone.utc)
    service = f"svc-{uuid.uuid4().hex[:8]}"
    spans = [_span(service, "POST /pay", now - timedelta(hours=h, minutes=-23), weight=100.0) for h in range(1, 288)]
    spans += [
        _span(service, "POST /pay", now - timedelta(days=3, hours=4), weight=50.0, error=True),
        _span(service, "POST /pay", now - timedelta(days=9), weight=500.0, error=True),
        # Inside the hour retention is about to cut through, a minute after its cutoff.
        _span(service, "POST /pay", now - timedelta(days=5) + timedelta(minutes=1), weight=1000.0, error=True),
    ]
    await measured_on.write_spans(get_tenant_id(), spans)
    await measured_on.apply_retention(
        RetentionSettings(raw_days=5, log_days=5, minute_rollup_days=5, hourly_rollup_days=5),
    )
    slo = SloDefinition(
        id=str(uuid.uuid4()), name="n", service_name=service, operation_name="POST /pay",
        slo_type=SloType.AVAILABILITY, target=0.99, window_days=30,
    )
    await storage.save_slo(slo)

    history = await budget_history(get_tenant_id(), slo, now)

    held = history.covered_from
    assert held is not None
    for point in [p for p in history.points[:-1] if p.at > held + timedelta(hours=12)][:6]:
        step_start = floor_to(held, timedelta(seconds=history.step_seconds))
        counted = [s for s in spans if floor_to(s.end_time, HOUR) >= held and step_start <= s.end_time < point.at]
        total = sum(s.sample_weight for s in counted)
        errors = sum(s.sample_weight for s in counted if s.is_error)
        assert point.budget_remaining == round(max(0.0, 1 - (errors / total) / 0.01), 4)


async def test_a_series_says_which_resolution_it_counted_at(store):
    tenant, now = _tenant(), datetime.now(timezone.utc)
    key = OperationKey("checkout", "POST /pay")

    recent = (await store.sli_series(tenant, [key], now - timedelta(hours=6), now, timedelta(minutes=5)))[key]
    old = (await store.sli_series(tenant, [key], now - timedelta(days=30), now, timedelta(hours=6)))[key]

    assert recent.resolution == timedelta(minutes=1)
    assert old.resolution == timedelta(hours=1)


async def test_with_no_percentile_asked_for_the_counts_are_the_same_and_no_p99_comes_back(store):
    """What a caller that only counts asks for: on a long range the histograms are most of the read."""
    tenant, key = "tenant-counts", OperationKey("counts", "GET /counts")
    base = floor_to(datetime.now(timezone.utc) - timedelta(hours=2), timedelta(hours=1))
    await store.write_spans(tenant, [
        _span(end=base + timedelta(minutes=i), service="counts", operation="GET /counts", duration_ms=100.0 + i, error=i == 0)
        for i in range(10)
    ])
    end = base + timedelta(hours=1)

    full = (await store.sli_series(tenant, [key], base, end, timedelta(hours=1)))[key].buckets
    counts = (await store.sli_series(tenant, [key], base, end, timedelta(hours=1), with_p99=False))[key].buckets
    assert [(b.start, b.total, b.errors) for b in counts] == [(b.start, b.total, b.errors) for b in full]
    assert full[0].latency_p99_ms is not None and all(b.latency_p99_ms is None and b.latency is None for b in counts)

    whole = (await store.sli_window(tenant, [key], base, end))[key]
    window = (await store.sli_window(tenant, [key], base, end, with_p99=False))[key]
    assert (window.total, window.errors) == (whole.total, whole.errors) == (10.0, 1.0)
    assert window.latency_p99_ms is None and whole.latency_p99_ms is not None


async def test_a_drill_downs_lookup_series_counts_what_any_series_does(store):
    """lookup=True bounds only how long a drill-down's read may take: for an operation and its whole service,
    as an SLI and every span, it counts what the same read without it does."""
    tenant, now, base = _tenant(), datetime.now(timezone.utc), _base()
    server = _span("lookup", "GET /lookup", base + timedelta(minutes=50), kind="SERVER")
    await store.write_spans(tenant, [
        server,
        *(_span("lookup", "GET /lookup", base + timedelta(minutes=i), 100.0 + i, error=i % 3 == 0, kind="SERVER")
          for i in range(10)),
        _span("lookup", "GET /lookup", base + timedelta(minutes=5), 30.0, weight=4.0, kind="CLIENT", parent=server.span_id),
    ])
    for key in (OperationKey("lookup", "GET /lookup"), OperationKey("lookup", None)):
        for all_spans in (False, True):
            asked = {"with_latency": True, "all_spans": all_spans, "resolution": MINUTE, "now": now}
            plain = await store.sli_series(tenant, [key], base, base + HOUR, 15 * MINUTE, **asked)
            looked_up = await store.sli_series(tenant, [key], base, base + HOUR, 15 * MINUTE, lookup=True, **asked)
            assert looked_up == plain, (key, all_spans)
            assert sum(b.total for b in plain[key].buckets) == (15.0 if all_spans else 11.0), (key, all_spans)


# --- what an SLI counts ------------------------------------------------------------
#
# A key with a deciding span (a SERVER, CONSUMER or unknown kind, with a parent or without) counts its
# entry spans: those, and its INTERNAL roots (a scheduled job's run). A key with none counts all its
# spans. Only a kind decides, never a missing parent: a CLIENT or PRODUCER span is a call out, and an
# INTERNAL span with no parent may be lost context. Every figure below is worked by hand at a 95%
# target: budget left = 1 - (bad / total) / 0.05, never under 0.


def _child(service: str, operation: str, end: datetime, weight: float = 1.0, *, kind: str, error: bool = False, ms: float = 100.0) -> SpanRecord:
    """A span with a parent, so its kind alone says whether it's an entry span."""
    return _span(service, operation, end, ms, error=error, weight=weight, kind=kind, parent="a-parent")


def _root(service: str, operation: str, end: datetime, weight: float = 1.0, *, kind: str, error: bool = False) -> SpanRecord:
    return _span(service, operation, end, error=error, weight=weight, kind=kind)


OP = "POST /pay"
ENTRY_TABLE = {
    # What each case's spans count, and whether they decide that the key has entry spans.
    "failed calls out under a server operation's name": (
        lambda at: [_child("svc", OP, at, 100.0, kind="SERVER"), _child("svc", OP, at, 20.0, kind="CLIENT", error=True)],
        OP, 100.0, 0.0, 1.0,
    ),
    "a service with only calls out, a person's SLO on them": (
        lambda at: [_child("svc", OP, at, 340.0, kind="CLIENT"), _child("svc", OP, at, 60.0, kind="CLIENT", error=True)],
        OP, 400.0, 60.0, 0.0,  # 15% bad is 3 budgets
    ),
    "a service-wide SLO, other spans under other names": (
        lambda at: [
            _child("svc", OP, at, 100.0, kind="SERVER"),
            _child("svc", "GET inventory", at, 20.0, kind="CLIENT", error=True),
            _child("svc", "compute", at, 30.0, kind="INTERNAL"),
        ],
        None, 100.0, 0.0, 1.0,
    ),
    "a service-wide SLO, other spans under the same name": (
        lambda at: [
            _child("svc", OP, at, 100.0, kind="SERVER"),
            _child("svc", OP, at, 20.0, kind="CLIENT", error=True),
            _child("svc", OP, at, 30.0, kind="INTERNAL"),
        ],
        None, 100.0, 0.0, 1.0,
    ),
    "a service-wide SLO on a service with only calls out": (
        lambda at: [_child("svc", "GET a", at, 90.0, kind="CLIENT"), _child("svc", "GET b", at, 10.0, kind="PRODUCER", error=True)],
        None, 100.0, 10.0, 0.0,  # 10% bad is 2 budgets
    ),
    # A budget can read worse too: inner spans no longer water down real failures.
    "a service-wide SLO whose failures were diluted by inner work": (
        lambda at: [
            _child("svc", OP, at, 990.0, kind="SERVER"),
            _child("svc", OP, at, 10.0, kind="SERVER", error=True),
            _child("svc", "compute", at, 9000.0, kind="INTERNAL"),
        ],
        None, 1000.0, 10.0, 0.8,  # 1% bad is a fifth of the budget; over all 10,000 spans it read 98% left
    ),
    "an operation whose failures were diluted by inner spans of its name": (
        lambda at: [
            _child("svc", OP, at, 95.0, kind="SERVER"),
            _child("svc", OP, at, 5.0, kind="SERVER", error=True),
            _child("svc", OP, at, 100.0, kind="INTERNAL"),
        ],
        OP, 100.0, 5.0, 0.0,  # 5% bad is the whole budget; over all 200 spans it read 50% left
    ),
    # What else counts as an entry span.
    "CONSUMER spans are entry spans": (
        lambda at: [_child("svc", OP, at, 50.0, kind="CONSUMER"), _child("svc", OP, at, 10.0, kind="PRODUCER", error=True)],
        OP, 50.0, 0.0, 1.0,
    ),
    "an unknown kind is an entry span": (
        lambda at: [_child("svc", OP, at, 50.0, kind="UNSPECIFIED"), _child("svc", OP, at, 10.0, kind="CLIENT", error=True)],
        OP, 50.0, 0.0, 1.0,
    ),
    "no kind at all is an entry span": (
        lambda at: [_child("svc", OP, at, 50.0, kind=""), _child("svc", OP, at, 10.0, kind="INTERNAL", error=True)],
        OP, 50.0, 0.0, 1.0,
    ),
    "failures of an entry span count": (
        lambda at: [_child("svc", OP, at, 99.0, kind="SERVER"), _child("svc", OP, at, 1.0, kind="SERVER", error=True)],
        OP, 100.0, 1.0, 0.8,  # 1% bad is a fifth of the budget
    ),
    # Root spans: a missing parent never decides. A scheduled job's own operation has no deciding
    # span, so it counts all its spans, as an operation that serves nothing always has.
    "a scheduled job's own operation counts its runs": (
        lambda at: [
            _root("svc", "nightly", at, 98.0, kind="INTERNAL"),
            _root("svc", "nightly", at, 2.0, kind="INTERNAL", error=True),
            _child("svc", "nightly step", at, 10.0, kind="INTERNAL", error=True),
        ],
        "nightly", 100.0, 2.0, 0.6,  # 2% bad is 2/5 of the budget; its steps have their own name
    ),
    "a scheduled job's own operation counts all its spans, as it has no deciding span": (
        lambda at: [
            _root("svc", "nightly", at, 98.0, kind="INTERNAL"),
            _root("svc", "nightly", at, 2.0, kind="INTERNAL", error=True),
            _child("svc", "nightly", at, 10.0, kind="INTERNAL", error=True),
        ],
        "nightly", 110.0, 12.0, 0.0,  # 11% bad; read 100 and 2, 60% left, when its roots decided
    ),
    "an INTERNAL root counts beside what an operation serves": (
        lambda at: [
            _child("svc", OP, at, 95.0, kind="SERVER"),
            _root("svc", OP, at, 5.0, kind="INTERNAL", error=True),
            _child("svc", OP, at, 50.0, kind="INTERNAL", error=True),
        ],
        OP, 100.0, 5.0, 0.0,  # 5% bad is the whole budget; the failed work inside requests isn't counted
    ),
    # One stray parentless INTERNAL span under the name of work done inside requests.
    "one parentless inner span doesn't take a person's SLO off its inner work": (
        lambda at: [
            _child("svc", "validate", at, 340.0, kind="INTERNAL"),
            _child("svc", "validate", at, 60.0, kind="INTERNAL", error=True),
            _root("svc", "validate", at, 1.0, kind="INTERNAL"),
        ],
        "validate", 401.0, 60.0, 0.0,  # 15% bad is 3 budgets; read 1 and 0, 100% left, when it decided
    ),
    "a few failed parentless inner spans don't take it off its healthy inner work": (
        lambda at: [
            _child("svc", "validate", at, 1000.0, kind="INTERNAL"),
            _root("svc", "validate", at, 6.0, kind="INTERNAL", error=True),
        ],
        "validate", 1006.0, 6.0, 1 - (6.0 / 1006.0) / 0.05,  # 88% left; read 6 and 6, 0% left
    ),
    "parentless calls out under a server operation's name spend nothing of its budget": (
        lambda at: [_child("svc", OP, at, 100.0, kind="SERVER"), _root("svc", OP, at, 20.0, kind="CLIENT", error=True)],
        OP, 100.0, 0.0, 1.0,  # read 120 and 20, 0% left, when a CLIENT root was an entry span
    ),
    "parentless messages sent under a consumer's name spend nothing of its budget": (
        lambda at: [_child("svc", OP, at, 50.0, kind="CONSUMER"), _root("svc", OP, at, 10.0, kind="PRODUCER", error=True)],
        OP, 50.0, 0.0, 1.0,
    ),
    "CLIENT roots are counted with CLIENT children of their name, both calls out": (
        lambda at: [_root("svc", "GET inventory", at, 10.0, kind="CLIENT"), _child("svc", "GET inventory", at, 5.0, kind="CLIENT", error=True)],
        "GET inventory", 15.0, 5.0, 0.0,  # a third bad; read 10 and 0, 100% left, when the roots decided
    ),
    "a call-out key's one parentless call doesn't take it off its calls": (
        lambda at: [
            _child("svc", "GET inventory", at, 340.0, kind="CLIENT"),
            _child("svc", "GET inventory", at, 60.0, kind="CLIENT", error=True),
            _root("svc", "GET inventory", at, 1.0, kind="CLIENT"),
        ],
        "GET inventory", 401.0, 60.0, 0.0,  # 15% bad is 3 budgets; read 1 and 0, 100% left
    ),
    "a service-wide SLO with parentless calls out under other names": (
        lambda at: [_child("svc", OP, at, 100.0, kind="SERVER"), _root("svc", "GET inventory", at, 20.0, kind="CLIENT", error=True)],
        None, 100.0, 0.0, 1.0,  # read 120 and 20, 0% left
    ),
    # Services that serve nothing count everything, as before the entry-span rule.
    "a worker that serves nothing counts all its spans service-wide": (
        lambda at: [
            _root("svc", "poll", at, 50.0, kind="INTERNAL"),
            _child("svc", "process", at, 27.0, kind="INTERNAL"),
            _child("svc", "process", at, 3.0, kind="INTERNAL", error=True),
            _child("svc", "POST /sink", at, 10.0, kind="CLIENT"),
            _child("svc", "POST /sink", at, 10.0, kind="CLIENT", error=True),
        ],
        None, 100.0, 13.0, 0.0,  # 13% bad; read 50 and 0, 100% left, when its roots decided
    ),
    "a frontend on the AgentTel web SDK counts its fetch failures service-wide": (
        # Page loads, navigations and interactions are INTERNAL roots; fetches are CLIENT spans, under
        # an interaction or not (agenttel-web's span-factory.ts).
        lambda at: [
            _root("svc", "page_load /checkout", at, 100.0, kind="INTERNAL"),
            _root("svc", "click #pay", at, 50.0, kind="INTERNAL"),
            _child("svc", "fetch POST /api/pay", at, 190.0, kind="CLIENT"),
            _child("svc", "fetch POST /api/pay", at, 10.0, kind="CLIENT", error=True),
            _root("svc", "fetch GET /api/cart", at, 190.0, kind="CLIENT"),
            _root("svc", "fetch GET /api/cart", at, 10.0, kind="CLIENT", error=True),
        ],
        None, 550.0, 20.0, 1 - (20.0 / 550.0) / 0.05,  # 27% left; read 150 and 0, 100% left, page loads only
    ),
}


@pytest.mark.parametrize("case", ENTRY_TABLE)
async def test_an_sli_counts_entry_spans_if_it_has_any(store, case):
    write, operation, total, bad, left = ENTRY_TABLE[case]
    tenant, base, key = _tenant(), _base(), OperationKey("svc", operation)
    await store.write_spans(tenant, write(base + timedelta(minutes=5)))

    window = (await store.sli_window(tenant, [key], base, base + HOUR))[key]
    series = (await store.sli_series(tenant, [key], base, base + HOUR, HOUR))[key]

    assert (window.total, window.errors) == (total, bad)
    assert (series.buckets[0].total, series.buckets[0].errors) == (total, bad)
    assert budget_remaining(Counts(window.total, window.errors), 0.95) == pytest.approx(left)


# Every kind, with a parent ("p") and without: whether a key with deciding spans counts it, and
# whether it decides. Only the kind decides; the parent only tells an INTERNAL root (a job's run) from
# work inside a request.
SPAN_KINDS = [
    ("SERVER", "p", True, True), ("CONSUMER", "p", True, True), ("UNSPECIFIED", "p", True, True),
    ("", "p", True, True), ("SOMETHING", "p", True, True),
    ("CLIENT", "p", False, False), ("PRODUCER", "p", False, False), ("INTERNAL", "p", False, False),
    ("SERVER", "", True, True), ("CONSUMER", "", True, True), ("UNSPECIFIED", "", True, True),
    ("", "", True, True), ("SOMETHING", "", True, True),
    ("CLIENT", "", False, False), ("PRODUCER", "", False, False), ("INTERNAL", "", True, False),
]


@pytest.mark.parametrize(("kind", "parent", "entry", "decides"), SPAN_KINDS)
async def test_each_store_tells_an_entry_span_the_same_way(store, kind, parent, entry, decides):
    """Each next to a SERVER span of its name, weighing 10: it's counted only if it's an entry span too."""
    tenant, base, key = _tenant(), _base(), OperationKey("svc", OP)
    await store.write_spans(tenant, [
        _child("svc", OP, base, 1.0, kind="SERVER"),
        _span("svc", OP, base, weight=10.0, kind=kind, parent=parent),
    ])

    assert is_entry_span(kind, parent) is entry
    assert (await store.sli_window(tenant, [key], base, base + HOUR))[key].total == (11.0 if entry else 1.0)


@pytest.mark.parametrize(("kind", "parent", "entry", "decides"), SPAN_KINDS)
async def test_each_store_lets_only_a_deciding_span_decide(store, kind, parent, entry, decides):
    """Each alone under its name, weighing 10, beside a failed CLIENT call weighing 1, both an hour old:
    only a deciding span makes its key count only its entry spans, in every window. The same for the
    service read whole."""
    tenant, now = _tenant(), datetime.now(timezone.utc)
    key, whole = OperationKey("svc", OP), OperationKey("svc", None)
    await store.write_spans(tenant, [
        _span("svc", OP, now - timedelta(hours=1), weight=10.0, kind=kind, parent=parent),
        _child("svc", OP, now - timedelta(minutes=2), 1.0, kind="CLIENT", error=True),
    ])

    recent = await store.sli_window(tenant, [key, whole], now - timedelta(minutes=5), now)
    day = await store.sli_window(tenant, [key, whole], now - timedelta(days=1), now)

    assert is_deciding_span(kind) is decides
    for read in (key, whole):
        assert (recent[read].total, day[read].total) == ((0.0, 10.0) if decides else (1.0, 11.0))


def test_entry_kinds_are_still_what_they_were():
    assert {"INTERNAL", "CLIENT", "PRODUCER"} == NON_ENTRY_SPAN_KINDS
    assert ENTRY_ROOT_SPAN_KIND == "INTERNAL"


async def test_weights_of_entry_spans_are_summed_exactly(store):
    """Sampled spans: nothing is left over from taking the others away."""
    tenant, base, key = _tenant(), _base(), OperationKey("svc", OP)
    await store.write_spans(tenant, [
        _child("svc", OP, base, 3.3, kind="SERVER"),
        _child("svc", OP, base, 0.1, kind="CLIENT", error=True),
        _child("svc", "calls only", base, 0.7, kind="CLIENT"),
    ])

    assert (await store.sli_window(tenant, [key], base, base + HOUR))[key].total == 3.3
    quiet = (await store.sli_window(tenant, [key], base + HOUR, base + 2 * HOUR))[key]
    assert (quiet.total, quiet.latency_p99_ms) == (0.0, None)  # no data, not a tiny leftover


async def test_one_call_counts_each_key_by_its_own_rule(store):
    """In one read: an operation with only calls out counts them, and its service leaves them out."""
    tenant, base = _tenant(), _base()
    calls, served, whole = OperationKey("svc", "GET inventory"), OperationKey("svc", OP), OperationKey("svc", None)
    await store.write_spans(tenant, [
        _child("svc", OP, base, 100.0, kind="SERVER"),
        _child("svc", OP, base, 5.0, kind="CLIENT", error=True),
        _child("svc", "GET inventory", base, 20.0, kind="CLIENT", error=True),
    ])

    for keys in ([calls, served, whole], [whole], [calls], [served]):
        read = await store.sli_window(tenant, keys, base, base + HOUR)
        series = await store.sli_series(tenant, keys, base, base + HOUR, HOUR)
        expected = {calls: (20.0, 20.0), served: (100.0, 0.0), whole: (100.0, 0.0)}
        for key in keys:
            assert (read[key].total, read[key].errors) == expected[key]
            assert (series[key].buckets[0].total, series[key].buckets[0].errors) == expected[key]


async def test_all_spans_counts_every_span_for_a_reader_that_is_no_sli(store):
    tenant, base = _tenant(), _base()
    served, whole = OperationKey("svc", OP), OperationKey("svc", None)
    await store.write_spans(tenant, [
        _child("svc", OP, base, 100.0, kind="SERVER"),
        _child("svc", OP, base, 20.0, kind="CLIENT", error=True),
        _child("svc", "compute", base, 30.0, kind="INTERNAL"),
    ])

    read = await store.sli_window(tenant, [served, whole], base, base + HOUR, all_spans=True)
    series = await store.sli_series(tenant, [served, whole], base, base + HOUR, HOUR, all_spans=True)

    assert (read[served].total, read[served].errors) == (120.0, 20.0)
    assert (read[whole].total, read[whole].errors) == (150.0, 20.0)
    assert (series[served].buckets[0].total, series[whole].buckets[0].total) == (120.0, 150.0)


# Latency reads histograms, availability reads counts: both follow the rule.


async def test_latency_histograms_and_percentiles_count_what_the_rule_counts(store):
    tenant, base = _tenant(), _base()
    served, calls = OperationKey("svc", OP), OperationKey("svc", "GET inventory")
    fast, slow = histogram.bucket_index(50.0), histogram.bucket_index(900.0)
    await store.write_spans(tenant, [
        _child("svc", OP, base, 100.0, kind="SERVER", ms=50.0),
        _child("svc", OP, base, 20.0, kind="CLIENT", ms=900.0),
        _child("svc", "GET inventory", base, 80.0, kind="CLIENT", ms=50.0),
        _child("svc", "GET inventory", base, 20.0, kind="CLIENT", ms=900.0),
    ])
    keys = [served, calls]

    window = await store.sli_window(tenant, keys, base, base + HOUR, with_latency=True, with_p50=True)
    series = await store.sli_series(tenant, keys, base, base + HOUR, HOUR, with_latency=True, with_p50=True)
    inside = await store.sli_inside(tenant, keys, base, base + MINUTE, with_latency=True)

    for found in (window[served], series[served].buckets[0], inside[served][0]):
        assert found.latency == {fast: 100.0}
    assert window[served].latency_p99_ms == histogram.bucket_value(fast)
    assert series[served].buckets[0].latency_p99_ms == histogram.bucket_value(fast)
    for found in (window[calls], series[calls].buckets[0], inside[calls][0]):
        assert found.latency == {fast: 80.0, slow: 20.0}
    assert window[calls].latency_p99_ms == histogram.bucket_value(slow)


# Windows agree: which spans count doesn't depend on the range being read.


async def test_a_short_window_holding_only_calls_out_counts_none_of_them(store):
    tenant, now, key = _tenant(), datetime.now(timezone.utc), OperationKey("svc", OP)
    await store.write_spans(tenant, [
        _child("svc", OP, now - timedelta(days=3), 100.0, kind="SERVER"),
        _child("svc", OP, now - timedelta(minutes=2), 20.0, kind="CLIENT", error=True),
    ])

    for window in (timedelta(minutes=5), timedelta(hours=1), timedelta(days=1)):
        short = (await store.sli_window(tenant, [key], now - window, now))[key]
        assert (short.total, short.errors) == (0.0, 0.0)
        steps = (await store.sli_series(tenant, [key], now - window, now, window))[key]
        assert sum(b.total for b in steps.buckets) == 0.0
    long = (await store.sli_window(tenant, [key], now - timedelta(days=30), now))[key]
    assert (long.total, long.errors) == (100.0, 0.0)
    # The other readers of a key's series agree too.
    assert (await store.sli_inside(tenant, [key], now - timedelta(minutes=5), now))[key] == []
    assert (await store.sli_last_bucket(tenant, [key], now - timedelta(hours=1), now, MINUTE))[key] is None
    assert (await store.sli_first_request(tenant, [key], now - timedelta(hours=1), now))[key] is None


async def test_a_key_with_only_calls_out_counts_them_in_every_window(store):
    tenant, now, key = _tenant(), datetime.now(timezone.utc), OperationKey("svc", "GET inventory")
    called = floor_to(now - timedelta(minutes=2), MINUTE)
    await store.write_spans(tenant, [
        _child("svc", "GET inventory", now - timedelta(days=3), 80.0, kind="CLIENT"),
        _child("svc", "GET inventory", called, 20.0, kind="CLIENT", error=True),
    ])

    assert (await store.sli_window(tenant, [key], now - timedelta(minutes=5), now))[key].errors == 20.0
    assert (await store.sli_window(tenant, [key], now - timedelta(days=30), now))[key].total == 100.0
    assert [b.start for b in (await store.sli_inside(tenant, [key], called, called + MINUTE))[key]] == [called]
    assert (await store.sli_last_bucket(tenant, [key], now - timedelta(hours=1), now, MINUTE))[key] == called
    assert (await store.sli_first_request(tenant, [key], now - timedelta(hours=1), now))[key] == called


async def test_first_and_last_requests_are_of_what_a_key_counts(store):
    tenant, now, key = _tenant(), datetime.now(timezone.utc), OperationKey("svc", OP)
    served = floor_to(now - timedelta(hours=26), MINUTE)
    await store.write_spans(tenant, [
        _child("svc", OP, now - timedelta(hours=50), 5.0, kind="CLIENT"),
        _child("svc", OP, served, 10.0, kind="SERVER"),
        _child("svc", OP, now - timedelta(minutes=3), 5.0, kind="CLIENT"),
    ])
    whole = OperationKey("svc", None)

    firsts = await store.sli_first_request(tenant, [key, whole], now - timedelta(days=3), now)
    lasts = await store.sli_last_bucket(tenant, [key, whole], now - timedelta(days=3), now, MINUTE)

    assert firsts == {key: served, whole: served}
    assert lasts == {key: served, whole: served}


async def test_an_old_entry_span_stops_deciding_after_the_lookback(store):
    """A person's SLO on an operation that stopped serving 100 days ago and calls out now: its calls
    count. Its 91 days ago server spans don't read as no data for months."""
    tenant, now, key = _tenant(), datetime.now(timezone.utc), OperationKey("svc", OP)
    await store.write_spans(tenant, [
        _child("svc", OP, now - timedelta(days=100), 100.0, kind="SERVER"),
        _child("svc", OP, now - timedelta(hours=2), 20.0, kind="CLIENT", error=True),
    ])

    read = (await store.sli_window(tenant, [key], now - timedelta(days=1), now))[key]

    assert (read.total, read.errors) == (20.0, 20.0)


async def test_a_deciding_span_after_a_reads_now_decides_that_read_too(store):
    """The lookback has a start and no end, on every store alike: ClickHouse keeps only an operation's latest
    deciding span, so it can't be asked whether one came before a given now. A read pinned to a moment before
    a key's first served request counts as the key counts now: its calls out, uncounted. A store that ended
    the lookback at its read's now on its own would count them, and differ from the others."""
    tenant, now, key = _tenant(), datetime.now(timezone.utc), OperationKey("svc", OP)
    await store.write_spans(tenant, [
        _child("svc", OP, now - 30 * MINUTE, 20.0, kind="CLIENT", error=True),
        _child("svc", OP, now - 5 * MINUTE, 100.0, kind="SERVER"),
    ])
    pinned = now - 10 * MINUTE  # a chart's as_of, before the key's first served request

    read = (await store.sli_window(tenant, [key], pinned - HOUR, pinned, now=pinned))[key]

    assert (read.total, read.uncounted, read.sli_set) == (0.0, 20.0, SliSet.SERVED)


async def test_an_old_parentless_call_decides_nothing(measured_on):
    """A call made outside any request 45 days ago, and 60 of 400 calls failed since, all under one
    name. When a CLIENT root was an entry span, the 30-day budget counted none of them: no data, with
    its calls failing, for up to 90 days. Now it counts them: 15% bad is 3 budgets at 95%."""
    tenant, now, service = get_tenant_id(), datetime.now(timezone.utc), f"svc-{uuid.uuid4().hex[:8]}"
    await measured_on.write_spans(tenant, [
        _root(service, OP, now - timedelta(days=45), 1.0, kind="CLIENT"),
        _child(service, OP, now - timedelta(hours=26), 340.0, kind="CLIENT"),
        _child(service, OP, now - timedelta(hours=26), 60.0, kind="CLIENT", error=True),
    ])
    slo = _availability(service, OP)
    await storage.save_slo(slo)

    budget = (await measure_slos(tenant, [slo], now))[slo.id].budget

    assert (budget.has_data, budget.total, budget.bad, budget.budget_remaining) == (True, 400.0, 60.0, 0.0)


async def test_an_old_parentless_inner_span_decides_nothing(measured_on):
    """A person's SLO on work done inside requests: 60 of 400 inner spans failed a day ago, and one
    with no parent (lost context, a background thread) 45 days back. When an INTERNAL root decided, the
    30-day budget counted none of them: no data, stopped_serving, with its failures in the window, for
    up to 90 days. Now it counts them: 15% bad is 3 budgets at 95%."""
    tenant, now, service = get_tenant_id(), datetime.now(timezone.utc), f"svc-{uuid.uuid4().hex[:8]}"
    await measured_on.write_spans(tenant, [
        _root(service, "validate", now - timedelta(days=45), 1.0, kind="INTERNAL"),
        _child(service, "validate", now - timedelta(hours=26), 340.0, kind="INTERNAL"),
        _child(service, "validate", now - timedelta(hours=26), 60.0, kind="INTERNAL", error=True),
    ])
    slo = _availability(service, "validate")
    await storage.save_slo(slo)

    budget = (await measure_slos(tenant, [slo], now))[slo.id].budget

    assert (budget.has_data, budget.total, budget.bad, budget.budget_remaining) == (True, 400.0, 60.0, 0.0)
    assert budget.status_reason == "budget_spent"


async def test_a_serving_service_with_a_scheduled_job(store):
    """It serves POST /pay, runs a nightly job whose steps have their own name, calls out, and once
    started work inside a request's validation with no parent. Service-wide it counts what it serves and
    the job's runs (110, 1 failed), as each operation's own rule says: the job's own operation its runs,
    POST /pay what it serves, and the validation all its spans, the stray one too. When an INTERNAL root
    decided, the validation counted only that one span: 1 and 0, with 40 of 400 failing."""
    tenant, base = _tenant(), _base()
    at = base + timedelta(minutes=5)
    await store.write_spans(tenant, [
        _child("svc", OP, at, 100.0, kind="SERVER"),
        _root("svc", "nightly", at, 9.0, kind="INTERNAL"),
        _root("svc", "nightly", at, 1.0, kind="INTERNAL", error=True),
        _child("svc", "nightly step", at, 36.0, kind="INTERNAL"),
        _child("svc", "nightly step", at, 4.0, kind="INTERNAL", error=True),
        _child("svc", "GET inventory", at, 20.0, kind="CLIENT", error=True),
        _child("svc", "validate", at, 360.0, kind="INTERNAL"),
        _child("svc", "validate", at, 40.0, kind="INTERNAL", error=True),
        _root("svc", "validate", at, 1.0, kind="INTERNAL"),
    ])
    keys = [OperationKey("svc", name) for name in (None, OP, "nightly", "nightly step", "validate")]

    read = await store.sli_window(tenant, keys, base, base + HOUR)

    assert {key.operation_name: (read[key].total, read[key].errors) for key in keys} == {
        None: (111.0, 1.0),  # POST /pay, and the INTERNAL roots: the job's 10 and the stray one
        OP: (100.0, 0.0),
        "nightly": (10.0, 1.0),
        "nightly step": (40.0, 4.0),
        "validate": (401.0, 40.0),
    }
    whole = read[keys[0]]
    assert budget_remaining(Counts(whole.total, whole.errors), 0.95) == pytest.approx(1 - (1.0 / 111.0) / 0.05)


async def test_an_entry_span_past_retention_decides_nothing(store):
    """What a store no longer holds can't leave a key reading as no data."""
    tenant, now, key = _tenant(), datetime.now(timezone.utc), OperationKey("svc", OP)
    await store.write_spans(tenant, [
        _child("svc", OP, now - timedelta(days=5), 100.0, kind="SERVER"),
        _child("svc", OP, now - timedelta(hours=2), 20.0, kind="CLIENT", error=True),
    ])
    await store.apply_retention(RetentionSettings(raw_days=3, minute_rollup_days=3, hourly_rollup_days=3))

    read = (await store.sli_window(tenant, [key], now - timedelta(days=1), now))[key]

    assert (read.total, read.errors) == (20.0, 20.0)


async def test_deleting_a_tenant_forgets_its_entry_spans(store):
    tenant, now, key = _tenant(), datetime.now(timezone.utc), OperationKey("svc", OP)
    await store.write_spans(tenant, [_child("svc", OP, now - timedelta(hours=2), 100.0, kind="SERVER")])
    await store.delete_tenant(tenant)
    await store.write_spans(tenant, [_child("svc", OP, now - timedelta(hours=1), 20.0, kind="CLIENT", error=True)])

    read = (await store.sli_window(tenant, [key], now - timedelta(days=1), now))[key]

    assert (read.total, read.errors) == (20.0, 20.0)


async def test_a_resent_batch_of_both_classes_counts_once(store):
    tenant, base, key = _tenant(), _base(), OperationKey("svc", OP)
    spans = [_child("svc", OP, base, 100.0, kind="SERVER"), _child("svc", OP, base, 20.0, kind="CLIENT", error=True)]
    await store.write_spans(tenant, spans, dedup_token="a-batch")
    await store.write_spans(tenant, spans, dedup_token="a-batch")

    both = (await store.sli_window(tenant, [key], base, base + HOUR, all_spans=True))[key]
    served = (await store.sli_window(tenant, [key], base, base + HOUR))[key]

    assert (both.total, both.errors) == (120.0, 20.0)
    assert (served.total, served.errors) == (100.0, 0.0)


# Every reader of the SLI series, through the helpers the agents and the SLO API use.


def _availability(service: str, operation: str | None) -> SloDefinition:
    return SloDefinition(
        id=str(uuid.uuid4()), name="n", service_name=service, operation_name=operation,
        slo_type=SloType.AVAILABILITY, target=0.95,
    )


async def test_every_sli_reader_counts_only_what_the_operation_served(measured_on):
    """200 served and none failed, with 20 failed calls out of its name in the last 2 minutes: nothing
    is spent anywhere. On the old code the budget read 0%, and the 5-minute burn 20 budgets."""
    tenant, now, service = get_tenant_id(), datetime.now(timezone.utc), f"svc-{uuid.uuid4().hex[:8]}"
    key = OperationKey(service, OP)
    await measured_on.write_spans(tenant, [
        _child(service, OP, now - timedelta(days=3), 100.0, kind="SERVER"),
        _child(service, OP, now - timedelta(minutes=30), 100.0, kind="SERVER"),
        _child(service, OP, now - timedelta(minutes=2), 20.0, kind="CLIENT", error=True),
    ])
    slo = _availability(service, OP)
    await storage.save_slo(slo)
    five, hour = timedelta(minutes=5), timedelta(hours=1)

    reading = (await read_slos(tenant, [slo], now, [five, hour]))[slo.id]
    assert (reading.slo_window.total, reading.slo_window.bad) == (200.0, 0.0)
    assert (reading.current.total, reading.current.bad) == (100.0, 0.0)
    assert (reading.by_window[five].total, reading.by_window[five].bad) == (0.0, 0.0)
    assert (reading.by_window[hour].total, reading.by_window[hour].bad) == (100.0, 0.0)

    budget = (await measure_slos(tenant, [slo], now))[slo.id].budget
    assert (budget.total, budget.bad, budget.budget_remaining) == (200.0, 0.0, 1.0)
    assert (await budget_history(tenant, slo, now)).points[-1].budget_remaining == 1.0

    burns = (await burn_series(tenant, [slo], now - timedelta(days=4), now, HOUR, now=now))[slo.id]
    assert len(burns) == 2 and sum(p["bad"] for p in burns) == 0.0
    budgets = (await budget_series(tenant, [slo], now))[slo.id]
    assert budgets and all(p["budget_remaining"] == 1.0 and p["burn_rate"] == 0.0 for p in budgets)
    hours = (await hourly_counts(tenant, [slo], now))[slo.id]  # what a forecast walks
    assert (sum(c.total for c in hours), sum(c.bad for c in hours)) == (200.0, 0.0)
    points, _, _, _ = await sli_points(tenant, slo, now - timedelta(days=4), now, HOUR, now)  # the status history
    assert (sum(p["total"] for p in points), sum(p["bad"] for p in points)) == (200.0, 0.0)

    share = (await baseline_windows(tenant, [key], now))[key]  # a proposal's 14-day share
    assert (share.total, share.errors) == (200.0, 0.0)
    history = (await baseline_histories(tenant, [key], now))[key]
    assert history and all(row["error_rate"] == 0.0 for row in history)


async def test_the_running_hours_budget_is_the_budget_now_on_every_store(measured_on):
    """At half past, 50 failures 10 minutes into a 7-day window still count, and leave it before the
    hour is over: the running hour's point reads GET /budget's figure, a correction over part of the
    hour taken out, where the old code read the window ending at the end of the hour, without them."""
    tenant, service = get_tenant_id(), f"svc-{uuid.uuid4().hex[:8]}"
    now = floor_to(datetime.now(timezone.utc) - timedelta(minutes=30), HOUR) + timedelta(minutes=30)
    running, finished = floor_to(now, HOUR), floor_to(now, HOUR) - 5 * HOUR
    await measured_on.write_spans(tenant, [
        _span(service, OP, now - timedelta(days=3), weight=100_000.0),
        _span(service, OP, now - timedelta(days=7) + timedelta(minutes=10), weight=50.0, error=True),
        _span(service, OP, finished + timedelta(minutes=10), weight=1000.0),
        *[_span(service, OP, running + timedelta(minutes=1 + 5 * step), weight=100.0) for step in range(6)],
        _span(service, OP, running + timedelta(minutes=15), weight=20.0, error=True),
    ])
    slo = SloDefinition(
        id=str(uuid.uuid4()), name="n", service_name=service, operation_name=OP,
        slo_type=SloType.AVAILABILITY, target=0.999, window_days=7,
    )
    await storage.save_slo(slo)
    await storage.create_correction_window(CorrectionWindow(
        id=str(uuid.uuid4()), slo_id=slo.id, start=running + timedelta(minutes=10), end=running + timedelta(minutes=20),
        reason="load test",
    ))
    measured = (await measure_slos(tenant, [slo], now))[slo.id].budget
    assert (measured.total, measured.bad) == (101_450.0, 50.0)  # the corrected 220 out, the failures in

    budgets = (await budget_series(tenant, [slo], now))[slo.id]

    # The finished hour as before (50 of 101,050), the quiet hour after it left out.
    assert {p["timestamp"]: p["budget_remaining"] for p in budgets} == {
        finished.isoformat(): 0.5052, running.isoformat(): measured.budget_remaining,
    }


async def test_a_latency_slo_counts_only_what_the_operation_served(measured_on):
    """100 served fast, 20 calls out slow: nothing over the threshold, where the old code read 20 of 120."""
    tenant, now, service = get_tenant_id(), datetime.now(timezone.utc), f"svc-{uuid.uuid4().hex[:8]}"
    await measured_on.write_spans(tenant, [
        _child(service, OP, now - timedelta(days=2), 100.0, kind="SERVER", ms=50.0),
        _child(service, OP, now - timedelta(days=2), 20.0, kind="CLIENT", ms=900.0),
    ])
    slo = SloDefinition(
        id=str(uuid.uuid4()), name="n", service_name=service, operation_name=OP,
        slo_type=SloType.LATENCY, target=300.0, objective=0.99,
    )
    await storage.save_slo(slo)

    budget = (await measure_slos(tenant, [slo], now))[slo.id].budget

    assert (budget.total, budget.bad, budget.budget_remaining) == (100.0, 0.0, 1.0)


async def test_a_persons_slo_on_a_call_out_operation_stays_measured(measured_on):
    """What the coverage map keeps (test_coverage_counts_only_entry_operations_or_ones_with_an_slo)
    still has a budget: 80 good and 20 failed calls, 20% bad is 4 budgets."""
    tenant, now, service = get_tenant_id(), datetime.now(timezone.utc), f"svc-{uuid.uuid4().hex[:8]}"
    await measured_on.write_spans(tenant, [
        _child(service, "GET inventory", now - timedelta(days=2), 80.0, kind="CLIENT"),
        _child(service, "GET inventory", now - timedelta(minutes=2), 20.0, kind="CLIENT", error=True),
    ])
    slo = _availability(service, "GET inventory")
    await storage.save_slo(slo)
    five = timedelta(minutes=5)

    reading = (await read_slos(tenant, [slo], now, [five]))[slo.id]
    budget = (await measure_slos(tenant, [slo], now))[slo.id].budget

    assert (reading.by_window[five].total, reading.by_window[five].bad) == (20.0, 20.0)
    assert (budget.total, budget.bad, budget.budget_remaining) == (100.0, 20.0, 0.0)


async def test_a_service_wide_slo_counts_its_entry_spans(measured_on):
    tenant, now, service = get_tenant_id(), datetime.now(timezone.utc), f"svc-{uuid.uuid4().hex[:8]}"
    await measured_on.write_spans(tenant, [
        _child(service, OP, now - timedelta(days=2), 100.0, kind="SERVER"),
        _child(service, "GET inventory", now - timedelta(minutes=2), 20.0, kind="CLIENT", error=True),
        _child(service, "compute", now - timedelta(minutes=2), 30.0, kind="INTERNAL"),
    ])
    slo = _availability(service, None)
    await storage.save_slo(slo)

    budget = (await measure_slos(tenant, [slo], now))[slo.id].budget

    assert (budget.total, budget.bad, budget.budget_remaining) == (100.0, 0.0, 1.0)


async def test_a_services_traffic_and_charts_count_what_it_served(measured_on):
    """A service's traffic and its charts count as an SLO on it does: the 100 requests it served, not the
    call out that failed inside them or its inner work. A read of every span still sees all 150."""
    tenant, now, service = get_tenant_id(), datetime.now(timezone.utc), f"svc-{uuid.uuid4().hex[:8]}"
    start, at = now - timedelta(hours=1), now - timedelta(minutes=30)
    await measured_on.write_spans(tenant, [
        _child(service, OP, at, 100.0, kind="SERVER"),
        _child(service, OP, at, 20.0, kind="CLIENT", error=True),
        _child(service, "compute", at, 30.0, kind="INTERNAL"),
    ])

    numbers, covered = await services_traffic(tenant, [service], start, now, now=now)
    chart = await metrics_aggregator.query_timeseries(service, OP, "throughput_rpm", start, now)
    rates = (await metrics_aggregator.query_timeseries(service, OP, "error_rate", start, now)).points
    every = (await measured_on.sli_window(tenant, [OperationKey(service, None)], start, now, all_spans=True, now=now))

    assert numbers[service].requests_per_second == pytest.approx(100.0 / (now - covered).total_seconds())
    assert numbers[service].error_rate == 0.0
    step_minutes = chart.meta.step_seconds / 60
    assert [p["value"] for p in chart.points if p["value"]] == [pytest.approx(100.0 / step_minutes)]
    assert [p["value"] for p in rates if p["value"]] == []
    whole = every[OperationKey(service, None)]
    assert (whole.total, whole.errors) == (150.0, 20.0)


async def test_an_operation_that_stopped_serving_says_its_calls_arent_counted(measured_on):
    """It last served 40 days ago, inside the lookback, and its calls out go on and fail. Nothing it
    served is in the 30-day window, so there's no budget, and that isn't "no requests": the operation's
    charts show 400 calls. The window says how many the rule left out, and the reason says why."""
    tenant, now, service = get_tenant_id(), datetime.now(timezone.utc), f"svc-{uuid.uuid4().hex[:8]}"
    key, quiet = OperationKey(service, OP), OperationKey(service, "nothing at all")
    await measured_on.write_spans(tenant, [
        _child(service, OP, now - timedelta(days=40), 100.0, kind="SERVER"),
        _child(service, OP, now - timedelta(hours=26), 340.0, kind="CLIENT"),
        _child(service, OP, now - timedelta(hours=26), 60.0, kind="CLIENT", error=True),
    ])
    stopped, idle = _availability(service, OP), _availability(service, "nothing at all")
    for slo in (stopped, idle):
        await storage.save_slo(slo)

    measured = await measure_slos(tenant, [stopped, idle], now)
    window = await measured_on.sli_window(tenant, [key, quiet], now - timedelta(days=30), now)
    series = await measured_on.sli_series(tenant, [key], now - timedelta(days=30), now, timedelta(days=1))
    both = (await measured_on.sli_window(tenant, [key], now - timedelta(days=30), now, all_spans=True))[key]

    budget = measured[stopped.id].budget
    assert (budget.has_data, budget.status, budget.status_reason) == (False, "no_data", "stopped_serving")
    assert measured[idle.id].budget.status_reason == "no_requests"
    assert (window[key].total, window[key].uncounted) == (0.0, 400.0)
    assert sum(b.uncounted for b in series[key].buckets) == 400.0
    assert (window[quiet].total, window[quiet].uncounted) == (0.0, 0.0)
    assert (both.total, both.uncounted) == (400.0, 0.0)  # nothing is left out of a read of every span


async def test_an_operation_whose_requests_a_correction_covers_hasnt_stopped_serving(measured_on):
    """It served 100 requests 26 hours ago, all inside a correction window, and 50 calls out failed 10
    hours ago. With the correction removed it counts nothing, so there's no budget, but it served in
    the window: that's no_requests, as a window a correction covers whole reads, not stopped_serving
    ("served no requests in the last 30 days")."""
    tenant, now, service = get_tenant_id(), datetime.now(timezone.utc), f"svc-{uuid.uuid4().hex[:8]}"
    await measured_on.write_spans(tenant, [
        _child(service, OP, now - timedelta(hours=26), 100.0, kind="SERVER"),
        _child(service, OP, now - timedelta(hours=10), 50.0, kind="CLIENT", error=True),
    ])
    slo = _availability(service, OP)
    await storage.save_slo(slo)
    await storage.create_correction_window(CorrectionWindow(
        id=str(uuid.uuid4()), slo_id=slo.id, start=now - timedelta(hours=27), end=now - timedelta(hours=25), reason="load test",
    ))

    budget = (await measure_slos(tenant, [slo], now))[slo.id].budget
    window = (await measured_on.sli_window(tenant, [OperationKey(service, OP)], now - timedelta(days=30), now))[
        OperationKey(service, OP)
    ]

    assert (window.total, window.uncounted) == (100.0, 50.0)  # before the correction is removed
    assert (budget.has_data, budget.status, budget.status_reason) == (False, "no_data", "no_requests")


# Which set a read counted, and over what lookback the store decided it: what a budget, and a
# freeze resting on it, record, and what a lift on a change from it says to the person it goes to.


async def test_a_read_says_which_set_it_counted_and_how_far_back_it_looked(store):
    tenant, now, service = get_tenant_id(), datetime.now(timezone.utc), f"svc-{uuid.uuid4().hex[:8]}"
    await store.write_spans(tenant, [
        _child(service, OP, now - timedelta(days=1), kind="SERVER"), _child(service, "GET inventory", now - timedelta(days=1), kind="CLIENT"),
    ])
    keys = [OperationKey(service, OP), OperationKey(service, "GET inventory"), OperationKey(service, None)]

    window = await store.sli_window(tenant, keys, now - timedelta(days=2), now)
    series = await store.sli_series(tenant, keys, now - timedelta(days=2), now, timedelta(hours=1))
    every = await store.sli_window(tenant, keys, now - timedelta(days=2), now, all_spans=True)

    assert [(window[k].sli_set, window[k].entry_lookback_days) for k in keys] == [
        (SliSet.SERVED, 90), (SliSet.ALL, 90), (SliSet.SERVED, 90),
    ]
    assert {(b.sli_set, b.entry_lookback_days) for k in keys[::2] for b in series[k].buckets} == {(SliSet.SERVED, 90)}
    assert {(b.sli_set, b.entry_lookback_days) for b in series[keys[1]].buckets} == {(SliSet.ALL, 90)}
    assert {(b.sli_set, b.entry_lookback_days) for b in every.values()} == {(SliSet.ALL, None)}


async def test_the_lookback_a_read_says_is_the_stores_own(store, _pg_storage):
    """Postgres decides over its raw retention, ClickHouse over its hourly rollups', memory over what
    retention left it: a span 10 days back decides nothing past a 7- or 8-day lookback."""
    if isinstance(store, MemoryTelemetryStore):
        await store.apply_retention(RetentionSettings(raw_days=7))
        days = 7
    elif isinstance(store, PostgresTelemetryStore):
        store = PostgresTelemetryStore(_pg_storage, build_index=False, retention_days=7)
        days = 7
    else:
        await store.apply_retention(RetentionSettings(hourly_rollup_days=8))
        days = 8
    tenant, now, service = get_tenant_id(), datetime.now(timezone.utc), f"svc-{uuid.uuid4().hex[:8]}"
    await store.write_spans(tenant, [
        _child(service, OP, now - timedelta(days=10), kind="SERVER"), _child(service, OP, now - timedelta(days=1), kind="CLIENT"),
    ])
    key = OperationKey(service, OP)

    found = (await store.sli_window(tenant, [key], now - timedelta(days=2), now))[key]

    assert (found.sli_set, found.entry_lookback_days, found.total) == (SliSet.ALL, days, 1.0)


async def test_a_budget_says_what_its_sli_counted_and_keeps_it(measured_on):
    """It served 100 requests a day ago, and in the last hour only called out: the budget counts what it
    served over a 90-day lookback, and says its last hour served none. Saved, it reads back the same."""
    tenant, now, service = get_tenant_id(), datetime.now(timezone.utc), f"svc-{uuid.uuid4().hex[:8]}"
    await measured_on.write_spans(tenant, [
        _child(service, OP, now - timedelta(hours=26), 100.0, kind="SERVER"),
        _child(service, OP, now - timedelta(minutes=10), 5.0, kind="CLIENT", error=True),
        _child(service, "GET inventory", now - timedelta(minutes=10), 5.0, kind="CLIENT"),
    ])
    served, calls = _availability(service, OP), _availability(service, "GET inventory")
    for slo in (served, calls):
        await storage.save_slo(slo)

    measured = await measure_slos(tenant, [served, calls], now)
    for status in measured.values():
        await storage.save_slo_budget(status.budget)

    budget, other = measured[served.id].budget, measured[calls.id].budget
    assert (budget.total, budget.burn_rate, budget.sli_set, budget.entry_lookback_days, budget.served_none_last_hour) == (
        100.0, None, SliSet.SERVED, 90, True,
    )
    assert (other.total, other.sli_set, other.entry_lookback_days, other.served_none_last_hour) == (5.0, SliSet.ALL, 90, False)
    saved = await storage.get_slo_budget(served.id)
    assert (saved.sli_set, saved.entry_lookback_days, saved.served_none_last_hour) == (SliSet.SERVED, 90, True)


# --- warm-up: one start for an SLO's own history ----------------------------------------------------


async def _paying_since(store, monkeypatch, *, began: datetime, seen: datetime, first: datetime, now: datetime) -> SloDefinition:
    """An SLO on ``POST /pay``, which first served at ``first`` and every 5 minutes since, of a service first
    seen at ``seen``, on a store that began at ``began`` (one without a start of its own is as old as the
    install)."""
    if hasattr(store, "_started_at"):
        monkeypatch.setattr(store, "_started_at", began)
    service = f"svc-{uuid.uuid4().hex[:8]}"
    await storage.save_service(Service(name=service, first_seen=seen, last_seen=now))
    spans = [_span(service, "GET /health", seen + MINUTE)]
    at = first
    while at < now:
        spans.append(_span(service, "POST /pay", at))
        at += 5 * MINUTE
    await store.write_spans(get_tenant_id(), spans)
    slo = SloDefinition(
        id=str(uuid.uuid4()), name="n", service_name=service, operation_name="POST /pay",
        slo_type=SloType.AVAILABILITY, target=0.99, created_at=first,
    )
    await storage.save_slo(slo)
    return slo


async def _status_bar(client, service: str, start: datetime, end: datetime) -> list[str]:
    """The service page's status bar over [start, end), in 10 slices: each slice's status."""
    response = await client.get(f"/api/services/{service}/status-history", params={
        "from": start.isoformat(), "to": end.isoformat(), "slices": 10,
    })
    assert response.status_code == 200, response.text
    return [segment["status"] for segment in response.json()["data"]["segments"]]


def _error_budget_agent() -> ErrorBudgetAgent:
    agent = ErrorBudgetAgent()
    agent.status = AgentStatus.RUNNING
    agent.config = AgentConfig(policy="auto-approve")
    return agent


# (store began, service first seen, operation's first request), in hours before now
YOUNG_OPERATIONS = {
    "fresh-install": (6, 6, 1),  # the store and the service 5 h before the operation
    "day-old-store": (25, 25, 20),
    "late-sighting": (30 * 24, 18, 20),  # the service row's first sighting 2 h after its spans began
}


@pytest.mark.parametrize("began,seen,first", YOUNG_OPERATIONS.values(), ids=YOUNG_OPERATIONS.keys())
async def test_warm_up_counts_from_the_operations_first_request_not_its_service(
    measured_on, monkeypatch, client, began, seen, first,
):
    """The SLO warms up for 24 h from its operation's first request, the point its covered_from has, so the
    SLO page's "Measured over" and the range it opens on start at one point, whenever its service was first
    seen and its store began. Until then the Error Budget agent sets no zone, warning or freeze, and the
    Report and the service's status bar count it as warming up."""
    now = datetime.now(timezone.utc)
    first_request = floor_to(now - first * HOUR, MINUTE)
    slo = await _paying_since(
        measured_on, monkeypatch, began=now - began * HOUR, seen=now - seen * HOUR, first=first_request, now=now,
    )

    await storage.save_slo_budget((await measure_slos(get_tenant_id(), [slo], now))[slo.id].budget)
    budget = (await client.get(f"/api/slos/{slo.id}/budget")).json()["data"]["budget"]
    observed = await _error_budget_agent().observe()
    report = await build_report(parse_time_range(window="24h", now=now))
    bar = await _status_bar(client, slo.service_name, first_request, now)

    until = datetime.fromisoformat(budget["warming_up_until"])
    assert budget["warming_up"] is True and until == first_request + WARMUP
    # The answer row's "Measured over the last N h" (24 h less the time to warming_up_until) and the
    # page's opening range (from covered_from) read one start.
    assert datetime.fromisoformat(budget["covered_from"]) == until - WARMUP
    assert slo.id in observed["warming_up_slos"]
    assert slo.id not in {entry["slo_id"] for entry in observed["budgets"]}
    assert next(row for row in report.slos if row.slo_id == slo.id).result == "warming_up"
    assert "warming_up" in bar and set(bar) <= {"warming_up", "no_data"}, bar


@pytest.mark.parametrize(
    "began,seen,first", [YOUNG_OPERATIONS["fresh-install"], YOUNG_OPERATIONS["late-sighting"]],
    ids=["fresh-install", "late-sighting"],
)
async def test_the_error_budget_agent_waits_a_day_from_the_operations_first_request(
    measured_on, monkeypatch, began, seen, first,
):
    """Its zones, warnings and freezes start a day after the operation's first request, not a day after
    its service was first seen or its store began."""
    now = datetime.now(timezone.utc)
    first_request = floor_to(now - first * HOUR, MINUTE)
    slo = await _paying_since(
        measured_on, monkeypatch, began=now - began * HOUR, seen=now - seen * HOUR, first=first_request, now=now,
    )

    before = (await measure_slos(get_tenant_id(), [slo], first_request + WARMUP - MINUTE))[slo.id].budget
    after = (await measure_slos(get_tenant_id(), [slo], first_request + WARMUP + MINUTE))[slo.id].budget
    await storage.save_slo_budget(after)
    observed = await _error_budget_agent().observe()

    assert before.warming_up and before.warming_up_until == first_request + WARMUP
    assert after.has_data and not after.warming_up and after.warming_up_until is None
    assert slo.id not in observed["warming_up_slos"]
    assert slo.id in {entry["slo_id"] for entry in observed["budgets"]}


async def test_an_slo_on_an_operation_with_weeks_of_history_isnt_warming_up(measured_on, monkeypatch, client):
    """Created two hours ago on an operation that first served 20 days ago, stopped, and came back an hour ago:
    its first request is 20 days back, so it isn't warming up, and coming back doesn't warm it up again.

    The status bar's slices are aligned to the clock, so the one holding now can start after the newest span.
    Created two hours back, the SLO is judged on every slice its spans of the last hour fall in, wherever the
    slices' edges land; created a minute back, it was judged only on the last, and read no_slo whenever that
    slice held no span."""
    now = datetime.now(timezone.utc)
    if hasattr(measured_on, "_started_at"):
        monkeypatch.setattr(measured_on, "_started_at", now - timedelta(days=30))
    service = f"svc-{uuid.uuid4().hex[:8]}"
    await storage.save_service(Service(name=service, first_seen=now - timedelta(days=30), last_seen=now))
    await measured_on.write_spans(get_tenant_id(), [
        *[_span(service, "POST /pay", now - timedelta(days=20, hours=h)) for h in range(3)],
        *[_span(service, "POST /pay", now - timedelta(minutes=m)) for m in range(5, 60, 5)],
    ])
    slo = SloDefinition(
        id=str(uuid.uuid4()), name="n", service_name=service, operation_name="POST /pay",
        slo_type=SloType.AVAILABILITY, target=0.99, created_at=now - 2 * HOUR,
    )
    await storage.save_slo(slo)

    budget = (await measure_slos(get_tenant_id(), [slo], now))[slo.id].budget
    report = await build_report(parse_time_range(window="24h", now=now))
    bar = await _status_bar(client, service, now - 6 * HOUR, now)

    assert budget.has_data and not budget.warming_up and budget.warming_up_until is None
    assert next(row for row in report.slos if row.slo_id == slo.id).result == "met"
    assert "healthy" in bar and "warming_up" not in bar, bar
