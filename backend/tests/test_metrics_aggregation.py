"""Chart series and the dashboard summary, read from the telemetry store.

Before the store, the "p99" chart plotted raw span durations, and the error
rate and p50 charts were empty for plain OpenTelemetry apps. Now the chart
metrics come from the SLI series computed from spans.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient

from agenttel_server.core.metrics import metrics_aggregator
from agenttel_server.data.storage import storage
from agenttel_server.models.service import Operation
from agenttel_server.models.telemetry_store import MetricPoint, SpanRecord
from agenttel_server.platform.telemetry_store import telemetry_store
from agenttel_server.platform.telemetry_store.series import HOUR, floor_to


def _base() -> datetime:
    return floor_to(datetime.now(timezone.utc) - timedelta(hours=2), HOUR)


def _span(service: str, operation: str, end: datetime, ms: float, error: bool = False) -> SpanRecord:
    return SpanRecord(
        trace_id=uuid.uuid4().hex, span_id=uuid.uuid4().hex[:16], service_name=service,
        operation_name=operation, start_time=end - timedelta(milliseconds=ms), end_time=end,
        duration_ms=ms, status_code=2 if error else 0, is_error=error,
    )


@pytest.fixture
def service() -> str:
    return f"payments-{uuid.uuid4().hex[:6]}"


async def _seed(tenant: str, service: str, base: datetime) -> None:
    # Minute 0: 99 fast requests and 1 slow failed one; minute 1: 10 requests on another operation.
    spans = [_span(service, "POST /pay", base + timedelta(seconds=i % 60), 20.0) for i in range(99)]
    spans.append(_span(service, "POST /pay", base + timedelta(seconds=30), 2000.0, error=True))
    spans += [_span(service, "GET /status", base + timedelta(minutes=1, seconds=i), 5.0) for i in range(10)]
    await telemetry_store.write_spans(tenant, spans)


async def test_p99_chart_shows_a_percentile_not_raw_spans(isolated_test_tenant, service):
    base = _base()
    await _seed(isolated_test_tenant, service, base)
    points = (await metrics_aggregator.query_timeseries(
        service, "POST /pay", "latency_p99_ms", base, base + timedelta(minutes=3), "1m",
    )).points
    # One point per minute with traffic: the p99 of 100 requests, not 100 points.
    assert [p["timestamp"] for p in points] == [base.isoformat()]
    assert points[0]["value"] == pytest.approx(20.0, rel=0.025)


async def test_error_rate_p50_and_throughput_for_a_plain_otel_service(isolated_test_tenant, service):
    base = _base()
    await _seed(isolated_test_tenant, service, base)
    window = (base, base + timedelta(minutes=2), "1m")

    errors = (await metrics_aggregator.query_timeseries(service, "", "error_rate", *window)).points
    assert [p["value"] for p in errors] == [pytest.approx(0.01), 0.0]  # whole service: 1/100, then 0/10

    p50 = (await metrics_aggregator.query_timeseries(service, "", "latency_p50_ms", *window)).points
    assert p50[0]["value"] == pytest.approx(20.0, rel=0.025)

    rpm = (await metrics_aggregator.query_timeseries(service, "all", "throughput_rpm", *window)).points
    assert [p["value"] for p in rpm] == [100.0, 10.0]


async def test_services_without_spans_fall_back_to_metric_points(isolated_test_tenant, service):
    base = _base()
    await telemetry_store.write_metric_points(isolated_test_tenant, [
        MetricPoint(service_name=service, operation_name="POST /pay", metric_name="latency_p99_ms",
                    timestamp=base + timedelta(seconds=10), value=250.0),
    ])
    points = (await metrics_aggregator.query_timeseries(
        service, "POST /pay", "latency_p99_ms", base, base + timedelta(minutes=2), "1m",
    )).points
    assert points == [{
        "timestamp": base.isoformat(), "value": 250.0, "bucket_start": base.isoformat(),
        "avg": 250.0, "min": 250.0, "max": 250.0, "sum": 250.0, "count": 1,
    }]


async def test_dashboard_summary_per_operation(isolated_test_tenant, service):
    now = datetime.now(timezone.utc)
    await storage.save_operation(Operation(name="POST /pay", service_name=service))
    await telemetry_store.write_spans(isolated_test_tenant, [
        _span(service, "POST /pay", now - timedelta(minutes=3), 40.0, error=(i == 0)) for i in range(4)
    ])
    summary = await metrics_aggregator.query_dashboard_summary(service)
    stats = summary["operations"]["POST /pay"]
    assert stats["latency_p99_ms"]["max"] == pytest.approx(40.0, rel=0.025)
    assert stats["error_rate"]["avg"] == pytest.approx(0.25)


async def test_timeseries_api_shape_and_rollup_route_is_gone(client: AsyncClient, isolated_test_tenant, service):
    base = _base()
    await _seed(isolated_test_tenant, service, base)
    response = await client.get(
        f"/api/metrics/{service}/timeseries",
        params={"metric": "throughput_rpm", "start": base.isoformat(),
                "end": (base + timedelta(minutes=2)).isoformat(), "resolution": "1m"},
    )
    assert response.status_code == 200
    assert [p["value"] for p in response.json()["data"]] == [100.0, 10.0]

    gone = await client.post("/api/metrics/rollup")
    assert gone.status_code == 410
