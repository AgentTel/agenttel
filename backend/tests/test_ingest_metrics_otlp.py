"""OTLP metrics ingestion tests — /v1/metrics endpoint with gauge, sum, and histogram."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from httpx import AsyncClient

from agenttel_server.api import ingest_metrics
from agenttel_server.auth import dependencies
from agenttel_server.models.telemetry_store import K8sMetricQuery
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


# --- metrics from k8s resources -----------------------------------------------------------------

_POD = [
    {"key": "k8s.cluster.name", "value": {"stringValue": "prod"}},
    {"key": "k8s.namespace.name", "value": {"stringValue": "shop"}},
    {"key": "k8s.node.name", "value": {"stringValue": "node-1"}},
    {"key": "k8s.pod.name", "value": {"stringValue": "checkout-1"}},
    {"key": "k8s.pod.uid", "value": {"stringValue": "uid-1"}},
    {"key": "k8s.deployment.name", "value": {"stringValue": "checkout"}},
]
_CONTAINER = [*_POD, {"key": "k8s.container.name", "value": {"stringValue": "app"}}]


def _nanos(when: datetime) -> str:
    return str(int(when.timestamp()) * 1_000_000_000)


def _resource_metrics(resource: list[dict], *metrics: dict) -> dict:
    return {"resource": {"attributes": resource}, "scopeMetrics": [{"metrics": list(metrics)}]}


async def _send(client: AsyncClient, *resource_metrics: dict) -> dict:
    resp = await client.post(
        "/v1/metrics", json={"resourceMetrics": list(resource_metrics)},
        headers={"X-AgentTel-API-Key": await _create_key(client)},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _k8s_values(store, tenant: str):
    now = datetime.now(timezone.utc)
    found = await store.k8s_metric_values(tenant, K8sMetricQuery(start=now - timedelta(days=1), end=now), now=now)
    return found.values


async def test_a_k8s_resource_without_a_service_keeps_its_points(
    client: AsyncClient, isolated_test_tenant, memory_telemetry_store,
):
    when = datetime.now(timezone.utc) - timedelta(minutes=5)
    body = await _send(client, _resource_metrics(
        _CONTAINER,
        {"name": "k8s.container.restarts", "gauge": {"dataPoints": [{"asInt": "3", "timeUnixNano": _nanos(when)}]}},
        {"name": "k8s.container.cpu_limit", "unit": "{cpu}", "gauge": {"dataPoints": [{"asDouble": 0.5}]}},
    ), _resource_metrics(
        _POD,
        # A delta sum, stored as sent (a cumulative one's first point is only its stream's reference).
        {"name": "k8s.pod.network.io", "unit": "By", "sum": {"isMonotonic": True, "aggregationTemporality": 1,
         "dataPoints": [{"asInt": "1200", "timeUnixNano": _nanos(when), "attributes": [
             {"key": "interface", "value": {"stringValue": "eth0"}},
             {"key": "direction", "value": {"stringValue": "receive"}},
         ]}]}},
    ))

    assert body["data"] == {"processed": 3, "dropped": 0, "rejected": 0}
    assert memory_telemetry_store._points == {}  # none on the service path
    cpu, restarts, io = await _k8s_values(memory_telemetry_store, isolated_test_tenant)
    assert (restarts.object_kind, restarts.object_name, restarts.pod, restarts.metric_name, restarts.last_value) == (
        "container", "app", "checkout-1", "k8s.container.restarts", 3.0,
    )
    assert (restarts.cluster, restarts.namespace, restarts.node, restarts.workload_kind, restarts.workload_name) == (
        "prod", "shop", "node-1", "deployment", "checkout",
    )
    assert restarts.last_at == when.replace(microsecond=0)
    assert restarts.resource_attributes["k8s.container.name"] == "app"
    assert (cpu.metric_name, cpu.last_value) == ("k8s.container.cpu_limit", 0.5)  # the name as sent
    assert (io.object_kind, io.object_name, io.metric_name, io.attributes, io.last_value) == (
        "pod", "checkout-1", "k8s.pod.network.io", {"direction": "receive", "interface": "eth0"}, 1200.0,
    )


async def test_a_resource_with_no_service_and_no_k8s_object_is_still_dropped(
    client: AsyncClient, isolated_test_tenant, memory_telemetry_store,
):
    body = await _send(client, _resource_metrics(
        [{"key": "host.name", "value": {"stringValue": "vm-1"}}, {"key": "k8s.cluster.name", "value": {"stringValue": "prod"}}],
        {"name": "system.cpu.utilization", "gauge": {"dataPoints": [{"asDouble": 0.4}, {"asDouble": 0.5}]}},
    ))
    assert body["data"] == {"processed": 0, "dropped": 2, "rejected": 0}
    assert await _k8s_values(memory_telemetry_store, isolated_test_tenant) == []


async def test_a_service_with_k8s_attributes_stays_on_the_service_path(
    client: AsyncClient, isolated_test_tenant, memory_telemetry_store,
):
    body = await _send(client, _resource_metrics(
        [{"key": "service.name", "value": {"stringValue": "checkout"}}, *_CONTAINER],
        {"name": "queue.depth", "gauge": {"dataPoints": [{"asDouble": 7.0}]}},
    ))
    assert body["data"]["processed"] == 1
    assert [p.service_name for p in memory_telemetry_store._points[isolated_test_tenant]] == ["checkout"]
    assert await _k8s_values(memory_telemetry_store, isolated_test_tenant) == []


async def test_one_resource_sends_k8s_metrics_and_its_services_own(
    client: AsyncClient, isolated_test_tenant, memory_telemetry_store, monkeypatch,
):
    """A container's resource with a ``service.name``, as the k8sattributes processor gives it: its ``k8s.*`` and
    ``container.*`` gauges and sums are k8s points, a histogram so named and the app's own metrics are the
    service's, and every cumulative sum and histogram goes to the streams' state in one call."""
    calls: list[list] = []
    real = ingest_metrics.cumulative_streams.observe

    async def observe(tenant_id, points):
        calls.append([stream for stream, _ in points])
        return await real(tenant_id, points)

    monkeypatch.setattr(ingest_metrics.cumulative_streams, "observe", observe)
    when = datetime.now(timezone.utc) - timedelta(minutes=5)
    counter = {"isMonotonic": True, "aggregationTemporality": 2, "dataPoints": [
        {"asInt": "9", "startTimeUnixNano": _nanos(when - timedelta(minutes=10)), "timeUnixNano": _nanos(when)},
    ]}
    body = await _send(client, _resource_metrics(
        [{"key": "service.name", "value": {"stringValue": "checkout"}}, *_CONTAINER],
        {"name": "k8s.container.restarts", "gauge": {"dataPoints": [{"asInt": "2", "timeUnixNano": _nanos(when)}]}},
        {"name": "container.cpu.time", "unit": "s", "sum": counter},
        {"name": "container.latency", "histogram": {"aggregationTemporality": 2, "dataPoints": [
            {"count": "2", "sum": 3.0, "bucketCounts": ["1", "1"], "explicitBounds": [1.0], "timeUnixNano": _nanos(when)},
        ]}},
        {"name": "orders.placed", "sum": counter},
        {"name": "queue.depth", "gauge": {"dataPoints": [{"asDouble": 7.0, "timeUnixNano": _nanos(when)}]}},
    ))

    # A cumulative point's first is only its stream's reference: nothing stored for either counter or the
    # histogram.
    assert body["data"] == {"processed": 2, "dropped": 0, "rejected": 0}
    assert [(p.service_name, p.metric_name) for p in memory_telemetry_store._points[isolated_test_tenant]] == [
        ("checkout", "queue.depth"),
    ]
    [restarts] = await _k8s_values(memory_telemetry_store, isolated_test_tenant)
    assert (restarts.object_kind, restarts.metric_name, restarts.last_value) == ("container", "k8s.container.restarts", 2.0)
    assert restarts.resource_attributes["service.name"] == "checkout"
    assert len(calls) == 1 and len(calls[0]) == 3  # both counters and the histogram


async def test_k8s_points_too_old_not_finite_or_in_a_histogram_are_not_kept(
    client: AsyncClient, isolated_test_tenant, memory_telemetry_store, monkeypatch,
):
    monkeypatch.setattr(ingest_metrics.settings, "retention_raw_days", 7)
    now = datetime.now(timezone.utc)
    body = await _send(client, _resource_metrics(
        _POD,
        {"name": "k8s.pod.phase", "gauge": {"dataPoints": [
            {"asInt": "2", "timeUnixNano": _nanos(now - timedelta(days=8))},  # past the raw retention: rejected
            {"asInt": "2", "timeUnixNano": _nanos(now + timedelta(days=1))},  # from the future: kept as now
            {"asDouble": "NaN"}, {"asDouble": "Infinity"},  # not finite: dropped
        ]}},
        {"name": "k8s.pod.latency", "histogram": {"dataPoints": [
            {"count": "2", "sum": 3.0, "bucketCounts": ["1", "1"], "explicitBounds": [1.0]},
        ]}},  # the k8s receivers send no histograms: dropped
    ))

    assert body["data"] == {"processed": 1, "dropped": 3, "rejected": 1}
    assert body["partialSuccess"]["rejectedDataPoints"] == 1
    [phase] = await _k8s_values(memory_telemetry_store, isolated_test_tenant)
    assert phase.count == 1 and now <= phase.last_at <= datetime.now(timezone.utc)


async def test_one_request_with_both_kinds_writes_each_once(
    client: AsyncClient, isolated_test_tenant, memory_telemetry_store, monkeypatch,
):
    calls: list[str] = []
    for name in ("write_k8s_metric_points", "write_metric_points"):
        write = getattr(memory_telemetry_store, name)

        async def recorded(*args, _write=write, _name=name, **kwargs):
            calls.append(_name)
            return await _write(*args, **kwargs)

        monkeypatch.setattr(memory_telemetry_store, name, recorded)
    payload = (
        _resource_metrics(
            [{"key": "service.name", "value": {"stringValue": "checkout"}}],
            {"name": "queue.depth", "gauge": {"dataPoints": [{"asDouble": 7.0, "timeUnixNano": "1"}]}},
        ),
        _resource_metrics(_POD, {"name": "k8s.pod.phase", "gauge": {"dataPoints": [{"asInt": "2"}]}}),
    )
    monkeypatch.setattr(ingest_metrics.settings, "retention_raw_days", 0)  # keeps the 1970 point

    body = await _send(client, *payload)
    assert body["data"] == {"processed": 2, "dropped": 0, "rejected": 0}
    assert calls == ["write_k8s_metric_points", "write_metric_points"]  # the one every store dedups, first
    assert len(memory_telemetry_store._points[isolated_test_tenant]) == 1
    assert len(await _k8s_values(memory_telemetry_store, isolated_test_tenant)) == 1
