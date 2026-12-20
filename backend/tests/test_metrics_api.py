"""A service chart says the plan it read: GET /api/metrics/{service}/timeseries answers with ``meta``.

    spans in the range ──────────────▶ source "spans": the SLI series' own plan, which a drill-down
                                       sends back to count what its bars counted
    no spans, or a metric they can't ─▶ source "metric_points": nothing to drill into
    answer

Each chart request plans against its own now: ``as_of``, and says how long a closed bucket can still
take late spans: ``settle_seconds``, the drill-down's SETTLE, so a chart judges a settling bucket as a
drill-down on it does.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import pytest
from httpx import AsyncClient

from agenttel_server.data.storage import storage
from agenttel_server.models.telemetry_store import MetricPoint, OperationKey, SpanRecord
from agenttel_server.platform.drill import SETTLE
from agenttel_server.platform.telemetry_store import telemetry_store
from agenttel_server.platform.telemetry_store.series import HOUR, MINUTE, floor_to


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _span(service: str, operation: str, end: datetime, ms: float = 20.0, error: bool = False) -> SpanRecord:
    return SpanRecord(
        trace_id=uuid.uuid4().hex, span_id=uuid.uuid4().hex[:16], service_name=service,
        operation_name=operation, start_time=end - timedelta(milliseconds=ms), end_time=end,
        duration_ms=ms, status_code=2 if error else 0, is_error=error,
    )


@pytest.fixture
def service() -> str:
    return f"payments-{uuid.uuid4().hex[:6]}"


async def _timeseries(client: AsyncClient, service: str, **params: str) -> dict:
    response = await client.get(f"/api/metrics/{service}/timeseries", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value)


async def test_a_span_chart_says_the_plan_it_read(client: AsyncClient, isolated_test_tenant, service):
    base = floor_to(_now() - timedelta(hours=2), HOUR)
    # Minute 0: 100 requests, one failed; minute 1: 10.
    spans = [_span(service, "POST /pay", base + timedelta(seconds=i % 60), error=i == 0) for i in range(100)]
    spans += [_span(service, "GET /status", base + timedelta(minutes=1, seconds=i)) for i in range(10)]
    await telemetry_store.write_spans(isolated_test_tenant, spans)
    start, end = base + timedelta(seconds=20), base + timedelta(minutes=2, seconds=30)  # neither on a minute

    before = _now()
    body = await _timeseries(client, service, metric="throughput_rpm", start=start.isoformat(), end=end.isoformat(), resolution="1m")

    meta = body["meta"]
    assert before <= _time(meta["as_of"]) <= _now()
    assert (_time(meta["from"]), _time(meta["to"])) == (base, end)  # the first bucket's start; the asked end
    assert (meta["step_seconds"], meta["resolution_seconds"], meta["source"]) == (60, 60, "spans")
    assert meta["settle_seconds"] == SETTLE.total_seconds() == 300  # how long a closed bucket still takes late spans
    assert [p["value"] for p in body["data"]] == [100.0, 10.0, 0.0]
    # A read planned with the meta counts the first bar's requests: every span of the service, as the chart.
    [series] = (await telemetry_store.sli_series(
        isolated_test_tenant, [OperationKey(service, None)], base, base + MINUTE, MINUTE,
        all_spans=True, now=_time(meta["as_of"]), resolution=timedelta(seconds=meta["resolution_seconds"]),
    )).values()
    assert [(b.total, b.errors) for b in series.buckets] == [(100.0, 1.0)]


async def test_a_month_long_span_chart_reads_hours(client: AsyncClient, isolated_test_tenant, service):
    now = _now()
    await telemetry_store.write_spans(isolated_test_tenant, [_span(service, "POST /pay", now - timedelta(hours=1))])
    start = now - timedelta(days=30)

    meta = (await _timeseries(client, service, metric="error_rate", start=start.isoformat(), end=now.isoformat()))["meta"]

    # 30 days in about 360 points is a step of 2 hours; a range starting over 7 days ago is read in hours.
    assert (meta["step_seconds"], meta["resolution_seconds"], meta["source"]) == (7200, 3600, "spans")
    assert _time(meta["from"]) == floor_to(start, timedelta(hours=2))


async def test_a_chart_from_metric_points_says_so(client: AsyncClient, isolated_test_tenant, service):
    """No spans: the chart is the service's OTLP metric points, which nothing drills into."""
    base = floor_to(_now() - timedelta(hours=2), HOUR)
    await telemetry_store.write_metric_points(isolated_test_tenant, [
        MetricPoint(service_name=service, operation_name="POST /pay", metric_name="latency_p99_ms",
                    timestamp=base + timedelta(seconds=10), value=250.0),
    ])

    body = await _timeseries(
        client, service, metric="latency_p99_ms", operation="POST /pay",
        start=(base + timedelta(seconds=20)).isoformat(), end=(base + timedelta(minutes=2)).isoformat(), resolution="1m",
    )

    assert [p["value"] for p in body["data"]] == [250.0]
    meta = body["meta"]
    assert (meta["source"], meta["step_seconds"], meta["resolution_seconds"]) == ("metric_points", 60, 60)
    assert meta["settle_seconds"] == SETTLE.total_seconds()
    assert (_time(meta["from"]), _time(meta["to"])) == (base, base + timedelta(minutes=2))


async def test_a_metric_spans_dont_answer_is_drawn_from_metric_points(client: AsyncClient, isolated_test_tenant, service):
    base = floor_to(_now() - timedelta(hours=2), HOUR)
    await telemetry_store.write_spans(isolated_test_tenant, [_span(service, "POST /pay", base + timedelta(seconds=5))])
    await telemetry_store.write_metric_points(isolated_test_tenant, [
        MetricPoint(service_name=service, operation_name="POST /pay", metric_name="latency_mean_ms",
                    timestamp=base + timedelta(seconds=10), value=40.0),
    ])

    body = await _timeseries(
        client, service, metric="latency_mean_ms", start=base.isoformat(), end=(base + timedelta(minutes=2)).isoformat(),
    )

    assert [p["value"] for p in body["data"]] == [40.0]
    assert body["meta"]["source"] == "metric_points"


@pytest.mark.parametrize("operation", ["GET /users/:id/orders", "GET /products/[id]", "checkout", "GET /a?b=50%"])
async def test_current_metrics_answer_for_any_operation_name(client: AsyncClient, service: str, operation: str):
    """The name is one encoded path part; the server decodes it before it picks a route, "/" included."""
    await storage.record_metrics(service, operation, {"computed_span_count": 12.0})
    response = await client.get(f"/api/metrics/{service}/{quote(operation, safe='')}")
    assert response.status_code == 200, response.text
    assert response.json()["data"] == {"computed_span_count": 12.0}
