"""An operation's request rate is the requests that arrived, whatever else the app sends.

    spans ──▶ per-minute counts ──▶ computed_throughput_rpm ──┐
                                                              ├──▶ Operations: the spans' rate first
    OTLP http.server.request.duration ──▶ throughput_rpm ─────┘    (server_values.SERVER_METRICS)
        DELTA, with its interval: count ÷ the interval's minutes, and its p50, p99, mean, error rate
        CUMULATIVE: the same, once its stream has a previous point, from the difference between the two
                    (a stream's first point, one running total, holds no rate, and its distribution is the
                    app's whole life, not the period)

The current Node.js SDK sends its HTTP metrics once a minute, by default, as a cumulative
histogram. Its count is everything the app has served since it started, and it was stored as
the operation's requests a minute: ``GET /users/:id`` read 1.9/s at first and 208/s an hour and
three quarters later, for an app serving 2/s. With the app's metrics off, the last of them stood,
beside a "Measured" time that kept moving with the spans.
"""

from __future__ import annotations

import contextlib
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import pytest
from httpx import AsyncClient
from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind

from agenttel_server.api import ingest_metrics
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.demo import seed as demo_seed
from agenttel_server.models.service import Operation, Service
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.redis_client import redis_client
from agenttel_server.platform.telemetry import sketch_aggregator as agg_module
from agenttel_server.platform.telemetry.derive import derive_pass
from agenttel_server.platform.telemetry.error_counters import error_counter_store
from agenttel_server.platform.telemetry.sketch_aggregator import (
    AGGREGATE_WINDOW_BUCKETS,
    SketchAggregator,
)
from agenttel_server.platform.telemetry.sketches import current_minute_bucket, sketch_store

PROTOBUF = {"Content-Type": "application/x-protobuf"}
CUMULATIVE, DELTA = 2, 1  # OTLP AggregationTemporality


def _forget_local() -> None:
    error_counter_store.clear()
    sketch_store._sketches.clear()
    sketch_store._tenant_counts.clear()


@pytest.fixture(autouse=True)
def _clean_stores():
    _forget_local()
    yield
    _forget_local()


@pytest.fixture
async def _redis():
    initialized_here = not redis_client.configured
    if initialized_here:
        await redis_client.initialize(settings.redis_url)
    for pattern in ("sketch*", "errcount*"):
        async for key in redis_client.client.scan_iter(match=pattern, count=200):
            await redis_client.client.delete(key)
    yield
    if initialized_here:
        with contextlib.suppress(Exception):
            await redis_client.close()
        redis_client._client = None


@pytest.fixture
def minute(monkeypatch) -> int:
    """The minute the aggregator takes as the running one, held still: a pass that read the clock a
    minute after the test did would drop the window's oldest minute."""
    now = current_minute_bucket()
    monkeypatch.setattr(agg_module, "current_minute_bucket", lambda: now)
    return now


def _nanos(when: datetime) -> str:
    return str(int(when.timestamp() * 1e9))


async def _send_spans(client: AsyncClient, svc: str, total: int, at: datetime) -> None:
    """``GET /users/:id`` SERVER spans, as the default OTLP/HTTP exporter sends them."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider(resource=Resource.create({"service.name": svc}))
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    end = int(at.timestamp() * 1e9)
    for _ in range(total):
        provider.get_tracer("app").start_span(
            "GET /users/:id", kind=SpanKind.SERVER, start_time=end - 30_000_000,
            attributes={"http.request.method": "GET", "http.route": "/users/:id", "http.response.status_code": 200},
        ).end(end_time=end)
    response = await client.post(
        "/v1/traces", content=encode_spans(exporter.get_finished_spans()).SerializeToString(), headers=PROTOBUF,
    )
    assert response.status_code == 200, response.text


def _duration_histogram(
    svc: str, temporality: int, points: list[tuple[int, int]], *, start: datetime | None, at: datetime,
) -> dict:
    """``http.server.request.duration`` for ``GET /users/:id``, as the OpenTelemetry SDKs send it:
    one data point per (status code, count)."""
    data_points = []
    for status, count in points:
        point = {
            "attributes": [
                {"key": "http.request.method", "value": {"stringValue": "GET"}},
                {"key": "http.route", "value": {"stringValue": "/users/:id"}},
                {"key": "http.response.status_code", "value": {"intValue": str(status)}},
            ],
            "timeUnixNano": _nanos(at),
            "count": str(count),
            "sum": count * 0.03,
            "bucketCounts": ["0", str(count), "0"],
            "explicitBounds": [0.01, 0.05],
        }
        if start is not None:
            point["startTimeUnixNano"] = _nanos(start)
        data_points.append(point)
    return {
        "resourceMetrics": [{
            "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": svc}}]},
            "scopeMetrics": [{
                "scope": {"name": "@opentelemetry/instrumentation-http"},
                "metrics": [{
                    "name": "http.server.request.duration",
                    "unit": "s",
                    "histogram": {"dataPoints": data_points, "aggregationTemporality": temporality},
                }],
            }],
        }],
    }


# --- the Operations row ---------------------------------------------------------------


async def test_a_cumulative_histogram_beside_spans_leaves_the_request_rate_to_the_spans(
    client: AsyncClient, monkeypatch, _redis, minute,
):
    """The tester's setup: spans, plus the Node SDK's default metrics. Two hours in, the histogram's
    count is the 14,400 requests served since the start; the last whole minutes held 600."""
    svc = "shop-api"
    now = datetime.now(timezone.utc)
    a_minute_ago = now - timedelta(minutes=1)
    await _send_spans(client, svc, 600, a_minute_ago)
    response = await client.post(
        "/v1/metrics",
        json=_duration_histogram(svc, CUMULATIVE, [(200, 14_100), (500, 300)], start=now - timedelta(hours=2), at=now),
    )
    assert response.status_code == 200, response.text

    with monkeypatch.context() as patch:  # an ingest process flushes; the worker reads Redis
        patch.setattr(agg_module, "_instance_id", "ingest-1")
        await SketchAggregator()._flush_once()
    _forget_local()
    await SketchAggregator()._aggregate_once()
    await derive_pass.derive_tenant(get_tenant_id())

    response = await client.get(f"/api/services/{quote(svc, safe='')}")
    assert response.status_code == 200, response.text
    row = next(op for op in response.json()["data"]["operations"] if op["name"] == "GET /users/:id")
    # 600 requests over the window's whole minutes: 120 a minute, 2/s. Not 14,400 a minute (240/s).
    assert row["throughput_rpm"] == pytest.approx(600 / AGGREGATE_WINDOW_BUCKETS)
    assert row["error_rate"] == 0.0  # the spans', not the histogram's 300 of 14,400 since the start
    # Nor did the histogram leave its lifetime figures for a row to fall back on once the spans stop.
    snapshot = await storage.get_metrics(svc, "GET /users/:id") or {}
    assert {"throughput_rpm", "latency_p50_ms", "latency_p99_ms", "latency_mean_ms", "error_rate"} & snapshot.keys() == set()


async def test_a_figure_left_by_metrics_that_stopped_gives_way_to_the_spans_rate(memory_telemetry_store):
    """A running total an earlier version stored stays in the snapshot when the app's metrics stop; the
    spans' rate, refreshed every pass, is the one shown, 0 once the spans stop too."""
    svc, op = "svc-stale", "GET /users/:id"
    now = datetime.now(timezone.utc)
    await storage.save_service(Service(name=svc, first_seen=now, last_seen=now))
    await storage.save_operation(Operation(name=op, service_name=svc, span_kind="SERVER", last_seen=now))
    await storage.record_metrics(svc, op, {"throughput_rpm": 12_480.0, "computed_throughput_rpm": 120.0})

    [row] = await storage.get_operations(svc)
    assert row.throughput_rpm == 120.0

    await storage.record_metrics(svc, op, {"computed_throughput_rpm": 0.0})  # a pass with no spans in its window
    [row] = await storage.get_operations(svc)
    assert row.throughput_rpm == 0.0


async def test_without_the_spans_rate_the_operation_keeps_its_other_figures(memory_telemetry_store):
    """Every server figure is put first the same way, and a figure with no server value is the snapshot's."""
    svc, op = "svc-figures", "GET /orders"
    now = datetime.now(timezone.utc)
    await storage.save_service(Service(name=svc, first_seen=now, last_seen=now))
    await storage.save_operation(Operation(name=op, service_name=svc, span_kind="SERVER", last_seen=now))
    await storage.record_metrics(svc, op, {
        "throughput_rpm": 90.0, "latency_p50_ms": 40.0, "latency_p99_ms": 400.0, "error_rate": 0.5,
        "computed_latency_p99_ms": 120.0, "computed_error_rate": 0.01,
        "computed_latency_p50_ms": 0.0,  # no spans in the window: no figure, so the snapshot's stands
    })

    [row] = await storage.get_operations(svc)
    assert (row.throughput_rpm, row.latency_p50_ms, row.latency_p99_ms, row.error_rate) == (90.0, 40.0, 120.0, 0.01)


# --- what OTLP ingest stores -----------------------------------------------------------


@pytest.fixture
def stored(monkeypatch) -> list:
    """The metric points ingest writes."""
    found: list = []

    async def write(tenant_id, points, dedup_token=None):
        found.extend(points)

    monkeypatch.setattr(ingest_metrics.telemetry_store.backend, "write_metric_points", write)
    return found


def _rates(points) -> list[tuple[str, float]]:
    return [(p.operation_name, p.value) for p in points if p.metric_name == "throughput_rpm"]


FIGURES = {"throughput_rpm", "latency_p50_ms", "latency_p99_ms", "latency_mean_ms", "error_rate"}


async def test_a_cumulative_histogram_gives_no_figure_for_the_period(client: AsyncClient, stored):
    """Its count is the app's running total, and its buckets, percentiles, mean and failed share are
    those of the app's whole life: none of them is the period's, which is what these names mean."""
    now = datetime.now(timezone.utc)
    response = await client.post(
        "/v1/metrics",
        json=_duration_histogram("svc", CUMULATIVE, [(200, 14_100), (500, 300)], start=now - timedelta(hours=2), at=now),
    )
    assert response.status_code == 200, response.text
    assert {p.metric_name for p in stored} & FIGURES == set()


async def test_a_delta_histogram_gives_the_figures_of_its_interval(client: AsyncClient, stored):
    now = datetime.now(timezone.utc)
    response = await client.post(
        "/v1/metrics",
        json=_duration_histogram("svc", DELTA, [(200, 100), (500, 20)], start=now - timedelta(seconds=60), at=now),
    )
    assert response.status_code == 200, response.text
    figures = {p.metric_name: p.value for p in stored if p.metric_name in FIGURES and p.metric_name != "latency_mean_ms"}
    assert figures.keys() == FIGURES - {"latency_mean_ms"}
    assert figures["error_rate"] == pytest.approx(20 / 120)
    assert figures["throughput_rpm"] == pytest.approx(120.0)
    assert 10 <= figures["latency_p50_ms"] <= 50  # its one bucket: 10 to 50 ms
    assert [p.value for p in stored if p.metric_name == "latency_mean_ms"] == [pytest.approx(30.0)] * 2


async def test_a_histogram_of_its_own_name_is_kept_as_it_comes(client: AsyncClient, stored):
    """One AgentTel doesn't read as a request figure is the app's own metric, under its own names. A cumulative
    one's first point is its stream's reference; the next stores its interval's figures, as a DELTA point of that
    interval does (its error rate among them)."""
    now = datetime.now(timezone.utc)
    for count, at in ((600, now - timedelta(minutes=1)), (720, now)):
        body = _duration_histogram("svc", CUMULATIVE, [(200, count)], start=now - timedelta(hours=2), at=at)
        body["resourceMetrics"][0]["scopeMetrics"][0]["metrics"][0]["name"] = "queue.wait"
        response = await client.post("/v1/metrics", json=body)
        assert response.status_code == 200, response.text
        if count == 600:
            assert stored == []
    assert {p.metric_name for p in stored} == {
        "queue.wait.count", "queue.wait.mean", "queue.wait.p50", "queue.wait.p99", "error_rate",
    }
    assert [p.value for p in stored if p.metric_name == "queue.wait.count"] == [120.0]


@pytest.mark.parametrize(("seconds", "counts", "rpm"), [
    (60, [(200, 100), (500, 20)], 120.0),  # every status code's requests, over a minute
    (30, [(200, 60)], 120.0),  # an SDK exporting every 30 s
    (10, [(200, 5)], 30.0),
])
async def test_a_delta_count_is_its_requests_over_its_interval(client: AsyncClient, stored, seconds, counts, rpm):
    now = datetime.now(timezone.utc)
    response = await client.post(
        "/v1/metrics",
        json=_duration_histogram("svc", DELTA, counts, start=now - timedelta(seconds=seconds), at=now),
    )
    assert response.status_code == 200, response.text
    assert _rates(stored) == [("GET /users/:id", pytest.approx(rpm))]


@pytest.mark.parametrize("temporality", [DELTA, 0], ids=["delta without a start", "temporality unspecified"])
async def test_a_count_with_no_interval_is_no_request_rate(client: AsyncClient, stored, temporality):
    now = datetime.now(timezone.utc)
    start = None if temporality == DELTA else now - timedelta(seconds=60)
    response = await client.post("/v1/metrics", json=_duration_histogram("svc", temporality, [(200, 60)], start=start, at=now))
    assert response.status_code == 200, response.text
    assert _rates(stored) == []


# --- the streaming rate -----------------------------------------------------------------


@pytest.fixture
def written(monkeypatch) -> dict[tuple[str, str], dict[str, float]]:
    found: dict[tuple[str, str], dict[str, float]] = {}

    async def record(svc: str, op: str, metrics: dict[str, float]) -> None:
        found.setdefault((svc, op), {}).update(metrics)

    async def no_baselines(tuples) -> None:
        return None

    monkeypatch.setattr(storage, "record_metrics", record, raising=False)
    monkeypatch.setattr(SketchAggregator, "_write_all_baselines", lambda self, tuples: no_baselines(tuples))
    return found


async def test_a_worker_reading_redis_counts_the_closed_minutes_over_those_minutes(written, monkeypatch, _redis, minute):
    """Ingest processes flush only closed minutes, so a worker reading Redis has none of the running one.
    Dividing by the part of it gone by as well read low: 2.1 to 2.3/s for an app serving 2.5/s."""
    tenant, now = get_tenant_id(), minute
    for bucket in range(now - AGGREGATE_WINDOW_BUCKETS, now):
        for i in range(150):
            error_counter_store.add(tenant, "items-api", "GET /items/{item_id}", bucket, i < 3)
    with monkeypatch.context() as patch:
        patch.setattr(agg_module, "_instance_id", "ingest-1")
        await SketchAggregator()._flush_once()
    _forget_local()

    await SketchAggregator()._aggregate_once()

    found = written[("items-api", "GET /items/{item_id}")]
    assert found["computed_throughput_rpm"] == 150.0
    assert found["computed_span_count"] == 150 * AGGREGATE_WINDOW_BUCKETS
    assert found["computed_error_rate"] == pytest.approx(3 / 150)


def _minutes_since(bucket: int) -> float:
    return (datetime.now(timezone.utc).timestamp() - bucket * 60) / 60


async def test_a_process_that_ingests_counts_its_running_minute_up_to_now(written, minute):
    """One process ingesting and aggregating (role all) holds the running minute: its requests count, and
    so does its time. An operation whose requests are all in it has a rate before the minute closes."""
    tenant, now = get_tenant_id(), minute
    for bucket in range(now - AGGREGATE_WINDOW_BUCKETS, now):
        for _ in range(150):
            error_counter_store.add(tenant, "svc-all", "GET /old", bucket, False)
    for _ in range(40):
        error_counter_store.add(tenant, "svc-all", "GET /old", now, False)
        error_counter_store.add(tenant, "svc-all", "GET /new", now, False)

    before = _minutes_since(now - AGGREGATE_WINDOW_BUCKETS)
    await SketchAggregator()._aggregate_once()
    after = _minutes_since(now - AGGREGATE_WINDOW_BUCKETS)

    old, new = written[("svc-all", "GET /old")], written[("svc-all", "GET /new")]
    assert 790 / after <= old["computed_throughput_rpm"] <= 790 / before
    assert old["computed_span_count"] == 790
    assert 40 / after <= new["computed_throughput_rpm"] <= 40 / before


# --- the demo ---------------------------------------------------------------------------


async def test_the_demos_spike_shows_in_the_request_rate(written, minute):
    """The demo's spans stand for the requests it describes (SampleRate), as a sampled app's do, so its
    traffic spike shows in the rate counted from them: 10,500 a minute at its peak, from 3,500."""
    await demo_seed.inject_failure("traffic_spike")

    await SketchAggregator()._aggregate_once()

    found = written[("web-gateway", "GET /")]
    # The window's whole minutes hold the ramp's last five steps, from about 7,400 a minute up to 10,500.
    assert 8_000 <= found["computed_throughput_rpm"] <= 10_500
    assert 0 < found["computed_error_rate"] < 0.01  # the ramp's 0.02% to 0.08%, not 0 or 100%


def test_a_demo_point_is_its_requests_split_by_outcome():
    point = {"throughput_rpm": 1200.0, "error_rate": 0.05, "latency_p50_ms": 40.0, "latency_p99_ms": 200.0}
    op = demo_seed.PAYFLOW_OPERATIONS["payment-engine"][0]
    spans = demo_seed._build_spans(
        "payment-engine", demo_seed.PAYFLOW_SERVICES["payment-engine"], op, point, "2026-12-25T10:00:00+00:00", minutes=5,
    )
    weights = {span["status_code"]: span["attributes"]["SampleRate"] for span in spans}
    assert weights == {200: 5_700, 500: 300}
