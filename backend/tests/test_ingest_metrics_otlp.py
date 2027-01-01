"""OTLP metrics ingestion tests — /v1/metrics endpoint with gauge, sum, and histogram."""

from __future__ import annotations

from httpx import AsyncClient

from agenttel_server.auth import dependencies
from agenttel_server.platform.ingest_stats import ingest_stats


async def _create_key(client: AsyncClient) -> str:
    """Helper: create an ingest key and return the raw key."""
    resp = await client.post(
        "/api/data-sources/keys",
        json={"name": "metrics-test-key", "client_name": "TestClient", "environment": "test"},
    )
    return resp.json()["data"]["raw_key"]


async def test_otlp_metrics_gauge(client: AsyncClient):
    key = await _create_key(client)

    resp = await client.post(
        "/v1/metrics",
        json={
            "resourceMetrics": [
                {
                    "resource": {
                        "attributes": [
                            {"key": "service.name", "value": {"stringValue": "gauge-svc"}},
                        ],
                    },
                    "scopeMetrics": [
                        {
                            "metrics": [
                                {
                                    "name": "cpu.utilization",
                                    "gauge": {
                                        "dataPoints": [{"asDouble": 75.5}],
                                    },
                                },
                            ],
                        },
                    ],
                },
            ],
        },
        headers={"X-AgentTel-API-Key": key},
    )

    assert resp.status_code == 200
    assert resp.json()["data"]["processed"] == 1


async def test_otlp_metrics_sum(client: AsyncClient):
    key = await _create_key(client)

    resp = await client.post(
        "/v1/metrics",
        json={
            "resourceMetrics": [
                {
                    "resource": {
                        "attributes": [
                            {"key": "service.name", "value": {"stringValue": "sum-svc"}},
                        ],
                    },
                    "scopeMetrics": [
                        {
                            "metrics": [
                                {
                                    "name": "http.requests",
                                    "sum": {
                                        "dataPoints": [{"asInt": 42}],
                                        "isMonotonic": True,
                                        "aggregationTemporality": 1,
                                    },
                                },
                            ],
                        },
                    ],
                },
            ],
        },
        headers={"X-AgentTel-API-Key": key},
    )

    assert resp.status_code == 200
    assert resp.json()["data"]["processed"] == 1


async def test_otlp_metrics_histogram(client: AsyncClient):
    key = await _create_key(client)

    resp = await client.post(
        "/v1/metrics",
        json={
            "resourceMetrics": [
                {
                    "resource": {
                        "attributes": [
                            {"key": "service.name", "value": {"stringValue": "hist-svc"}},
                        ],
                    },
                    "scopeMetrics": [
                        {
                            "metrics": [
                                {
                                    "name": "latency",
                                    "histogram": {
                                        "aggregationTemporality": 1,
                                        "dataPoints": [
                                            {
                                                "count": 100,
                                                "sum": 5000.0,
                                                "bucketCounts": [10, 40, 30, 15, 5],
                                                "explicitBounds": [10, 25, 50, 100],
                                            },
                                        ],
                                    },
                                },
                            ],
                        },
                    ],
                },
            ],
        },
        headers={"X-AgentTel-API-Key": key},
    )

    assert resp.status_code == 200
    data = resp.json()["data"]
    # count + mean + p50 + p99 = 4 data points minimum
    assert data["processed"] >= 4


async def test_ingest_stats_recorded(client: AsyncClient, monkeypatch, isolated_test_tenant):
    monkeypatch.setattr(dependencies, "PLATFORM_TENANT", isolated_test_tenant)  # the caller is the platform admin
    key = await _create_key(client)
    await ingest_stats.reset()

    # Ingest some metrics
    await client.post(
        "/v1/metrics",
        json={
            "resourceMetrics": [
                {
                    "resource": {
                        "attributes": [
                            {"key": "service.name", "value": {"stringValue": "stats-svc"}},
                        ],
                    },
                    "scopeMetrics": [
                        {
                            "metrics": [
                                {
                                    "name": "test.metric",
                                    "gauge": {
                                        "dataPoints": [{"asDouble": 1.0}],
                                    },
                                },
                            ],
                        },
                    ],
                },
            ],
        },
        headers={"X-AgentTel-API-Key": key},
    )

    # Check stats
    resp = await client.get("/api/ingest/stats")
    assert resp.status_code == 200
    stats = resp.json()["data"]
    assert stats["metrics"]["total"] > 0


async def test_otlp_metrics_empty_payload(client: AsyncClient):
    key = await _create_key(client)

    resp = await client.post(
        "/v1/metrics",
        json={"resourceMetrics": []},
        headers={"X-AgentTel-API-Key": key},
    )

    assert resp.status_code == 200
    assert resp.json()["data"]["processed"] == 0


async def test_otlp_metrics_drops_payload_without_service_name(client: AsyncClient):
    """Infra-style metrics with no service.name are dropped (counted, not silent)."""
    key = await _create_key(client)

    resp = await client.post(
        "/v1/metrics",
        json={
            "resourceMetrics": [
                {
                    "resource": {"attributes": []},
                    "scopeMetrics": [
                        {
                            "metrics": [
                                {
                                    "name": "node.cpu.utilization",
                                    "gauge": {
                                        "dataPoints": [
                                            {"asDouble": 42.0},
                                            {"asDouble": 43.0},
                                        ],
                                    },
                                },
                            ],
                        },
                    ],
                },
            ],
        },
        headers={"X-AgentTel-API-Key": key},
    )

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["processed"] == 0
    assert data["dropped"] == 2
