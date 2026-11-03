"""The telemetry store contract: every store must pass every test here.

Each test runs
against each store (in-memory, Postgres and ClickHouse) under fresh tenant
ids, so tests never see each other's data.

    store fixture ──▶ memory | postgres | clickhouse (testcontainers; CI: service containers)
    tenant ids ─────▶ test_<random> per test, A and B for isolation checks
    times ──────────▶ relative to now, minute-aligned (minute resolution)
"""

from __future__ import annotations

import math
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.data.storage import storage
from agenttel_server.models.service import Service
from agenttel_server.models.slo import CorrectionWindow, SloDefinition, SloType
from agenttel_server.models.telemetry_store import (
    LogQuery,
    LogRecord,
    MetricPoint,
    OperationKey,
    RetentionSettings,
    SpanOrder,
    SpanQuery,
    SpanRecord,
    TraceQuery,
)
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.slo.charts import budget_history
from agenttel_server.platform.slo.measure import measure_slos
from agenttel_server.platform.slo.reads import baseline_counts, hourly_counts
from agenttel_server.platform.telemetry_store import histogram, telemetry_store
from agenttel_server.platform.telemetry_store.base import (
    MAX_KEYS_PER_CALL,
    TelemetryStoreUnavailableError,
)
from agenttel_server.platform.telemetry_store.memory import MemoryTelemetryStore
from agenttel_server.platform.telemetry_store.postgres import PostgresTelemetryStore
from agenttel_server.platform.telemetry_store.series import HOUR, MINUTE, floor_to

STORES = ["memory", "postgres", "clickhouse"]


@pytest.fixture
async def _clickhouse_for_test(clickhouse_store):
    yield clickhouse_store
    # The session's store: put back the default retention (and TTLs) a test may have changed.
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
    span.events = [{"name": "exception", "attributes": {"exception.message": "boom"}}]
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


# --- service edges (#188) --------------------------------------------------------------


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


async def test_find_spans_breaks_ties_the_same_way(store):
    tenant, base = _tenant(), _base()
    end = base + timedelta(minutes=1)
    spans = [_span("svc", "op", end, 100.0, span_id=f"{n:016x}") for n in range(5)]
    await store.write_spans(tenant, spans)
    window = {"start": base, "end": end + timedelta(seconds=1)}
    for order in SpanOrder:
        found = await store.find_spans(tenant, SpanQuery(order=order, limit=2, **window))
        assert _ids(found) == [f"{4:016x}", f"{3:016x}"], order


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
    for query in (SpanQuery(**window), SpanQuery(service_name="svc", errors_only=True, **window)):
        assert _ids(await store.find_spans(tenant_a, query)) == _ids([mine])
        assert _ids(await store.find_spans(tenant_b, query)) == _ids([theirs])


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


async def test_delete_tenant_removes_only_that_tenant(store):
    tenant_a, tenant_b, base = _tenant(), _tenant(), _base()
    span_a, span_b = _span("svc", "op", base), _span("svc", "op", base)
    await store.write_spans(tenant_a, [span_a])
    await store.write_spans(tenant_b, [span_b])
    await store.delete_tenant(tenant_a)
    assert await store.get_trace(tenant_a, span_a.trace_id) == []
    assert len(await store.get_trace(tenant_b, span_b.trace_id)) == 1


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
    assert len(sent) == 4
    assert not [sql for sql in sent if "latency_buckets" in sql]

    sent.clear()
    await store.sli_series(tenant, [key], now - timedelta(days=1), now, HOUR)
    await store.sli_window(tenant, [key], now - timedelta(days=1), now)
    assert all("latency_buckets" in sql for sql in sent)  # the check can tell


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

    async def counted(sql, params):
        found = await real(sql, params)
        rows.append(len(found))
        return found

    monkeypatch.setattr(store, "_query", counted)
    return rows


async def test_an_operation_key_reads_only_its_operation(_clickhouse_for_test, monkeypatch):
    """The reader refuses a result over 100,000 rows: other operations must not count towards it."""
    store, tenant = _clickhouse_for_test, _tenant()
    base = floor_to(datetime.now(timezone.utc) - timedelta(hours=2), HOUR)
    await store.write_spans(tenant, [
        _span("svc", f"op{i}", base + timedelta(minutes=m, seconds=20)) for i in range(12) for m in range(60)
    ])
    rows = _rows_read(monkeypatch, store)
    key = OperationKey("svc", "op3")

    found = await store.sli_inside(tenant, [key], base, base + HOUR)
    series = await store.sli_series(tenant, [key], base, base + HOUR, MINUTE)

    assert len(found[key]) == 60 and sum(b.total for b in found[key]) == 60.0
    assert sum(b.total for b in series[key].buckets) == 60.0
    assert rows == [60, 60]


async def test_a_whole_service_key_is_one_row_per_bucket(_clickhouse_for_test, monkeypatch):
    store, tenant = _clickhouse_for_test, _tenant()
    base = floor_to(datetime.now(timezone.utc) - timedelta(hours=2), HOUR)
    await store.write_spans(tenant, [
        _span("svc", f"op{i}", base + timedelta(minutes=m, seconds=20)) for i in range(12) for m in range(60)
    ])
    rows = _rows_read(monkeypatch, store)
    key = OperationKey("svc", None)

    series = await store.sli_series(tenant, [key], base, base + HOUR, MINUTE)

    assert sum(b.total for b in series[key].buckets) == 720.0
    assert rows == [60]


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
