"""OTLP ingestion tests — /api/ingest/spans and /v1/traces endpoints."""

from __future__ import annotations

import pytest
from httpx import AsyncClient

from agenttel_server.data.storage import storage

# ---------------------------------------------------------------------------
# POST /api/ingest/spans — simple span ingestion
# ---------------------------------------------------------------------------


async def test_ingest_spans_creates_service(client: AsyncClient):
    response = await client.post(
        "/api/ingest/spans",
        json={
            "spans": [
                {
                    "service_name": "order-service",
                    "operation_name": "POST /api/orders",
                    "duration_ms": 120.5,
                    "status_code": 200,
                    "attributes": {
                        "agenttel.baseline.latency_p99_ms": 150.0,
                        "agenttel.baseline.error_rate": 0.01,
                        "agenttel.baseline.throughput_rpm": 100.0,
                    },
                },
            ],
        },
    )

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["processed"] == 1
    assert data["total"] == 1

    # Verify service was discovered
    svc = await storage.get_service("order-service")
    assert svc is not None
    assert svc.name == "order-service"

    # Verify operation was discovered
    ops = await storage.get_operations("order-service")
    assert len(ops) == 1
    assert ops[0].name == "POST /api/orders"


async def test_ingest_spans_records_metrics(client: AsyncClient):
    await client.post(
        "/api/ingest/spans",
        json={
            "spans": [
                {
                    "service_name": "user-service",
                    "operation_name": "GET /api/users",
                    "duration_ms": 45.0,
                    "status_code": 200,
                    "attributes": {
                        "agenttel.baseline.latency_p99_ms": 80.0,
                        "agenttel.baseline.error_rate": 0.005,
                        "agenttel.baseline.throughput_rpm": 500.0,
                    },
                },
            ],
        },
    )

    metrics = await storage.get_metrics("user-service", "GET /api/users")
    assert metrics is not None
    assert metrics["latency_p99_ms"] == pytest.approx(80.0)
    assert metrics["baseline_latency_p99_ms"] == pytest.approx(80.0)
    assert metrics["error_rate"] == pytest.approx(0.005)
    assert metrics["baseline_error_rate"] == pytest.approx(0.005)
    assert metrics["throughput_rpm"] == pytest.approx(500.0)
    assert metrics["baseline_throughput_rpm"] == pytest.approx(500.0)
    assert metrics["current_latency_ms"] == pytest.approx(45.0)


async def test_ingest_multiple_spans(client: AsyncClient):
    response = await client.post(
        "/api/ingest/spans",
        json={
            "spans": [
                {
                    "service_name": "svc-a",
                    "operation_name": "op-1",
                    "duration_ms": 10.0,
                    "status_code": 200,
                    "attributes": {},
                },
                {
                    "service_name": "svc-a",
                    "operation_name": "op-2",
                    "duration_ms": 20.0,
                    "status_code": 200,
                    "attributes": {},
                },
                {
                    "service_name": "svc-b",
                    "operation_name": "op-1",
                    "duration_ms": 30.0,
                    "status_code": 200,
                    "attributes": {},
                },
            ],
        },
    )

    assert response.status_code == 200
    assert response.json()["data"]["processed"] == 3

    services = await storage.list_services()
    names = {s.name for s in services}
    assert "svc-a" in names
    assert "svc-b" in names


async def test_ingest_spans_skips_empty_names(client: AsyncClient):
    response = await client.post(
        "/api/ingest/spans",
        json={
            "spans": [
                {"service_name": "", "operation_name": "op", "attributes": {}},
                {"service_name": "svc", "operation_name": "", "attributes": {}},
            ],
        },
    )

    assert response.status_code == 200
    assert response.json()["data"]["processed"] == 0


async def test_ingest_spans_error_status_code(client: AsyncClient):
    await client.post(
        "/api/ingest/spans",
        json={
            "spans": [
                {
                    "service_name": "err-svc",
                    "operation_name": "POST /fail",
                    "duration_ms": 50.0,
                    "status_code": 500,
                    "attributes": {},
                },
            ],
        },
    )

    metrics = await storage.get_metrics("err-svc", "POST /fail")
    assert metrics is not None
    assert metrics["is_error"] == 1.0


# ---------------------------------------------------------------------------
# POST /v1/traces — OTLP-format JSON
# ---------------------------------------------------------------------------


async def test_otlp_traces_basic(client: AsyncClient):
    response = await client.post(
        "/v1/traces",
        json={
            "resource_spans": [
                {
                    "resource": {
                        "attributes": [
                            {"key": "service.name", "value": {"stringValue": "payment-service"}},
                        ],
                    },
                    "scope_spans": [
                        {
                            "spans": [
                                {
                                    "name": "POST /api/payments",
                                    "traceId": "abc123",
                                    "spanId": "def456",
                                    "startTimeUnixNano": 1000000000000,
                                    "endTimeUnixNano": 1000150000000,
                                    "status": {"code": 200},
                                    "attributes": [
                                        {"key": "agenttel.baseline.error_rate", "value": {"doubleValue": 0.01}},
                                    ],
                                },
                            ],
                        },
                    ],
                },
            ],
        },
    )

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["processed"] == 1

    svc = await storage.get_service("payment-service")
    assert svc is not None

    ops = await storage.get_operations("payment-service")
    assert len(ops) == 1
    assert ops[0].name == "POST /api/payments"


async def test_otlp_traces_kv_list_format(client: AsyncClient):
    """OTLP key-value list format for resource attributes."""
    response = await client.post(
        "/v1/traces",
        json={
            "resource_spans": [
                {
                    "resource": {
                        "attributes": [
                            {
                                "key": "service.name",
                                "value": {"stringValue": "inventory-service"},
                            },
                        ],
                    },
                    "scope_spans": [
                        {
                            "spans": [
                                {
                                    "name": "GET /api/inventory",
                                    "traceId": "t1",
                                    "spanId": "s1",
                                    "attributes": [
                                        {
                                            "key": "agenttel.baseline.error_rate",
                                            "value": {"doubleValue": 0.005},
                                        },
                                        {
                                            "key": "agenttel.baseline.latency_p99_ms",
                                            "value": {"doubleValue": 60.0},
                                        },
                                    ],
                                },
                            ],
                        },
                    ],
                },
            ],
        },
    )

    assert response.status_code == 200
    assert response.json()["data"]["processed"] == 1

    svc = await storage.get_service("inventory-service")
    assert svc is not None

    metrics = await storage.get_metrics("inventory-service", "GET /api/inventory")
    assert metrics is not None
    assert metrics["error_rate"] == pytest.approx(0.005)
    assert metrics["latency_p99_ms"] == pytest.approx(60.0)


async def test_otlp_traces_duration_calculation(client: AsyncClient):
    """Duration is calculated from startTimeUnixNano/endTimeUnixNano."""
    start_ns = 1_700_000_000_000_000_000  # some timestamp in nanoseconds
    end_ns = start_ns + 250_000_000  # 250ms later

    response = await client.post(
        "/v1/traces",
        json={
            "resource_spans": [
                {
                    "resource": {
                        "attributes": [
                            {"key": "service.name", "value": {"stringValue": "latency-test-svc"}},
                        ],
                    },
                    "scope_spans": [
                        {
                            "spans": [
                                {
                                    "name": "GET /slow",
                                    "traceId": "t1",
                                    "spanId": "s1",
                                    "startTimeUnixNano": start_ns,
                                    "endTimeUnixNano": end_ns,
                                    "attributes": [],
                                },
                            ],
                        },
                    ],
                },
            ],
        },
    )

    assert response.status_code == 200

    metrics = await storage.get_metrics("latency-test-svc", "GET /slow")
    assert metrics is not None
    assert metrics["current_latency_ms"] == pytest.approx(250.0, abs=0.1)


async def test_otlp_traces_multiple_resource_spans(client: AsyncClient):
    response = await client.post(
        "/v1/traces",
        json={
            "resource_spans": [
                {
                    "resource": {
                        "attributes": [
                            {"key": "service.name", "value": {"stringValue": "svc-alpha"}},
                        ],
                    },
                    "scope_spans": [
                        {
                            "spans": [
                                {"name": "op-a", "traceId": "t1", "spanId": "s1", "attributes": []},
                            ],
                        },
                    ],
                },
                {
                    "resource": {
                        "attributes": [
                            {"key": "service.name", "value": {"stringValue": "svc-beta"}},
                        ],
                    },
                    "scope_spans": [
                        {
                            "spans": [
                                {"name": "op-b", "traceId": "t2", "spanId": "s2", "attributes": []},
                            ],
                        },
                    ],
                },
            ],
        },
    )

    assert response.status_code == 200
    assert response.json()["data"]["processed"] == 2

    assert await storage.get_service("svc-alpha") is not None
    assert await storage.get_service("svc-beta") is not None


# ---------------------------------------------------------------------------
# POST /v1/traces — parent_span_id extraction
# ---------------------------------------------------------------------------


async def test_otlp_traces_parent_span_id(client: AsyncClient):
    """parentSpanId from OTLP payload is persisted to spans table."""
    start_ns = 1_700_000_000_000_000_000
    end_ns = start_ns + 100_000_000  # 100ms

    response = await client.post(
        "/v1/traces",
        json={
            "resourceSpans": [
                {
                    "resource": {
                        "attributes": [
                            {"key": "service.name", "value": {"stringValue": "trace-test-svc"}},
                        ],
                    },
                    "scopeSpans": [
                        {
                            "spans": [
                                {
                                    "name": "GET /api/root",
                                    "traceId": "trace-parent-test-001",
                                    "spanId": "root-span-001",
                                    "parentSpanId": "",
                                    "kind": 2,
                                    "startTimeUnixNano": start_ns,
                                    "endTimeUnixNano": end_ns,
                                    "status": {"code": 1},
                                    "attributes": [],
                                },
                                {
                                    "name": "DB query",
                                    "traceId": "trace-parent-test-001",
                                    "spanId": "child-span-002",
                                    "parentSpanId": "root-span-001",
                                    "kind": 3,
                                    "startTimeUnixNano": start_ns + 10_000_000,
                                    "endTimeUnixNano": end_ns - 10_000_000,
                                    "status": {"code": 1},
                                    "attributes": [],
                                },
                            ],
                        },
                    ],
                },
            ],
        },
    )

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["processed"] == 2

    # Verify parent_span_id was persisted
    trace_spans = await storage.get_trace("trace-parent-test-001")
    assert len(trace_spans) == 2

    by_id = {s["id"]: s for s in trace_spans}
    root = by_id["root-span-001"]
    child = by_id["child-span-002"]

    # Root span has no parent
    assert root["parent_span_id"] is None
    # Child span references the root
    assert child["parent_span_id"] == "root-span-001"


async def test_otlp_traces_span_kind_and_timestamps(client: AsyncClient):
    """Span kind and timestamps from OTLP payload are correctly mapped."""
    start_ns = 1_700_000_000_000_000_000
    end_ns = start_ns + 200_000_000  # 200ms

    response = await client.post(
        "/v1/traces",
        json={
            "resourceSpans": [
                {
                    "resource": {
                        "attributes": [
                            {"key": "service.name", "value": {"stringValue": "kind-test-svc"}},
                        ],
                    },
                    "scopeSpans": [
                        {
                            "spans": [
                                {
                                    "name": "GET /api/data",
                                    "traceId": "trace-kind-test-001",
                                    "spanId": "kind-span-001",
                                    "kind": 2,
                                    "startTimeUnixNano": start_ns,
                                    "endTimeUnixNano": end_ns,
                                    "status": {"code": 1},
                                    "attributes": [],
                                },
                            ],
                        },
                    ],
                },
            ],
        },
    )

    assert response.status_code == 200

    trace_spans = await storage.get_trace("trace-kind-test-001")
    assert len(trace_spans) == 1
    span = trace_spans[0]
    assert span["span_kind"] == "SERVER"
    assert span["start_time"] != ""
    assert span["end_time"] != ""
