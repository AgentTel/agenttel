"""Ingest writes telemetry only; the derive pass builds the control plane from it.

    POST /api/ingest/spans, /v1/traces
      └─ telemetry_ingestion.ingest()  →  telemetry store, sketches, first-sight discovery
    derive_pass.derive_tenant()        →  metrics snapshot, services, operations (changes only)
"""

from __future__ import annotations

import time
import uuid
import zlib
from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient

from agenttel_server.config import settings
from agenttel_server.data.discovery import service_discovery
from agenttel_server.data.storage import storage
from agenttel_server.models.events import EventType
from agenttel_server.models.telemetry_store import LogQuery, OperationKey
from agenttel_server.platform.context import set_tenant_id
from agenttel_server.platform.telemetry.derive import (
    FULL_REWRITE_SEC,
    DerivePass,
    deploy_version_hash,
    snapshot_values,
)
from agenttel_server.platform.telemetry.ingest_events import ingest_events
from agenttel_server.platform.telemetry.ingestion import telemetry_ingestion
from agenttel_server.platform.telemetry.sketches import sketch_store
from agenttel_server.platform.telemetry.span_records import OTHER_OPERATION
from agenttel_server.platform.telemetry_store import telemetry_store
from agenttel_server.platform.telemetry_store.base import TelemetryStoreUnavailableError


def _service() -> str:
    return f"svc-{uuid.uuid4().hex[:8]}"


def _span(service: str, operation: str = "GET /items", **attributes) -> dict:
    return {
        "service_name": service,
        "operation_name": operation,
        "duration_ms": 20.0,
        "status_code": 200,
        "attributes": attributes,
    }


async def _window(tenant: str, service: str, operation: str):
    now = datetime.now(timezone.utc)
    key = OperationKey(service, operation)
    return (await telemetry_store.sli_window(tenant, [key], now - timedelta(minutes=10), now))[key]


class _Calls:
    """Wraps an async callable and records its calls."""

    def __init__(self, target):
        self.target = target
        self.calls: list[tuple] = []

    async def __call__(self, *args, **kwargs):
        self.calls.append(args)
        return await self.target(*args, **kwargs)


# --- ingest ---------------------------------------------------------------------------


async def test_old_spans_are_reported_as_otlp_partial_success(client: AsyncClient):
    service = _service()
    old = (datetime.now(timezone.utc) - timedelta(days=settings.retention_raw_days + 1)).isoformat()
    response = await client.post("/api/ingest/spans", json={"spans": [
        {**_span(service), "end_time": old},
        _span(service),
    ]})
    assert response.status_code == 200
    body = response.json()
    assert body["data"]["processed"] == 1 and body["data"]["rejected"] == 1
    assert body["partialSuccess"]["rejectedSpans"] == 1


async def test_a_full_batch_has_no_partial_success(client: AsyncClient):
    response = await client.post("/api/ingest/spans", json={"spans": [_span(_service())]})
    assert "partialSuccess" not in response.json()


async def test_store_down_answers_503_with_retry_after_and_skips_live_estimates(client: AsyncClient, monkeypatch):
    async def down(*args, **kwargs):
        raise TelemetryStoreUnavailableError("down")

    monkeypatch.setattr(telemetry_store.backend, "write_spans", down)
    discovered = _Calls(service_discovery.discover_service)
    monkeypatch.setattr(service_discovery, "discover_service", discovered)
    before = sketch_store.total_count()

    response = await client.post("/api/ingest/spans", json={"spans": [_span(_service())]})

    assert response.status_code == 503
    assert response.headers["Retry-After"] == "5"
    assert sketch_store.total_count() == before  # nothing counted that wasn't stored
    assert discovered.calls == []


async def test_first_sight_discovery_runs_once_per_service(monkeypatch):
    service = _service()
    discovered = _Calls(service_discovery.discover_service)
    monkeypatch.setattr(service_discovery, "discover_service", discovered)

    for _ in range(3):
        await telemetry_ingestion.ingest([_span(service)])

    assert len(discovered.calls) == 1
    assert await storage.get_service(service) is not None


async def test_failed_discovery_is_retried_on_the_next_span(monkeypatch):
    service = _service()
    real = service_discovery.discover_service
    attempts = []

    async def flaky(*args, **kwargs):
        attempts.append(args)
        if len(attempts) == 1:
            raise ConnectionError("postgres blip")
        return await real(*args, **kwargs)

    monkeypatch.setattr(service_discovery, "discover_service", flaky)

    outcome = await telemetry_ingestion.ingest([_span(service)])
    assert outcome.accepted == 1  # the spans are stored even when discovery fails
    assert await storage.get_service(service) is None

    await telemetry_ingestion.ingest([_span(service)])
    assert len(attempts) == 2
    assert await storage.get_service(service) is not None


async def test_operations_over_the_cap_are_stored_as_other(isolated_test_tenant, monkeypatch):
    monkeypatch.setattr(settings, "max_operations_per_service", 2)
    service = _service()

    outcome = await telemetry_ingestion.ingest([_span(service, f"op-{i}") for i in range(4)])

    assert (outcome.accepted, outcome.renamed) == (4, 2)
    assert (await _window(isolated_test_tenant, service, OTHER_OPERATION)).total == 2
    assert {op.name for op in await storage.get_operations(service)} == {"op-0", "op-1", OTHER_OPERATION}


async def test_sampled_spans_count_by_their_weight(client: AsyncClient, isolated_test_tenant):
    service = _service()
    start = time.time_ns() - 60_000_000_000
    response = await client.post("/v1/traces", json={"resourceSpans": [{
        "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service}}]},
        "scopeSpans": [{"spans": [{
            "name": "GET /items", "traceId": uuid.uuid4().hex, "spanId": uuid.uuid4().hex[:16],
            "traceState": "ot=th:8", "startTimeUnixNano": start, "endTimeUnixNano": start + 10_000_000,
            "status": {"code": 2},
        }]}],
    }]})
    assert response.status_code == 200

    bucket = await _window(isolated_test_tenant, service, "GET /items")
    assert (bucket.total, bucket.errors) == (2.0, 2.0)  # half were sampled out: each kept span counts twice


async def test_a_span_events_time_reaches_the_trace_route_as_iso_utc(client: AsyncClient):
    """The span panel shows an event's ``time``; ``""`` when the span sent none."""
    start = (time.time_ns() // 1_000_000_000 - 60) * 1_000_000_000  # a whole second
    trace_id = uuid.uuid4().hex
    response = await client.post("/v1/traces", json={"resourceSpans": [{
        "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": _service()}}]},
        "scopeSpans": [{"spans": [{
            "name": "POST /checkout", "traceId": trace_id, "spanId": uuid.uuid4().hex[:16],
            "startTimeUnixNano": start, "endTimeUnixNano": start + 4_000_000_000,
            "events": [
                {"name": "cache.miss", "timeUnixNano": str(start + 1_500_000_000),
                 "attributes": [{"key": "cache.key", "value": {"stringValue": "cart:42"}}]},
                {"name": "cart.loaded"},
            ],
        }]}],
    }]})
    assert response.status_code == 200

    [span] = (await client.get(f"/api/traces/{trace_id}")).json()["data"]["spans"]
    at = datetime.fromtimestamp(start // 1_000_000_000, tz=timezone.utc) + timedelta(seconds=1.5)
    assert span["events"] == [
        {"name": "cache.miss", "time": at.isoformat(), "attributes": {"cache.key": "cart:42"}},
        {"name": "cart.loaded", "time": "", "attributes": {}},
    ]
    assert at.isoformat().endswith(".500000+00:00")


async def test_one_bad_attribute_value_does_not_fail_ingest_or_derive(isolated_test_tenant):
    service = _service()
    outcome = await telemetry_ingestion.ingest([_span(
        service,
        **{"agenttel.baseline.latency_p99_ms": "fast", "agenttel.anomaly.score": "high",
           "agenttel.baseline.error_rate": 0.02},
    )])
    assert outcome.accepted == 1

    await DerivePass().derive_tenant(isolated_test_tenant)
    metrics = await storage.get_metrics(service, "GET /items")
    assert metrics["error_rate"] == pytest.approx(0.02)
    assert "latency_p99_ms" not in metrics


# --- derive pass ----------------------------------------------------------------------


async def test_derive_keeps_tenants_apart():
    service = _service()
    tenants = dict(zip((f"test_{uuid.uuid4().hex[:8]}" for _ in range(2)), (80.0, 999.0)))
    derive = DerivePass()
    for tenant, p99 in tenants.items():
        set_tenant_id(tenant)
        await telemetry_ingestion.ingest([_span(service, **{"agenttel.baseline.latency_p99_ms": p99})])
    for tenant in tenants:
        await derive.derive_tenant(tenant)
    for tenant, p99 in tenants.items():
        set_tenant_id(tenant)
        assert (await storage.get_metrics(service, "GET /items"))["latency_p99_ms"] == p99


async def test_derive_writes_only_what_changed(isolated_test_tenant, monkeypatch):
    service = _service()
    await telemetry_ingestion.ingest([_span(service, **{
        "agenttel.baseline.latency_p99_ms": 80.0, "agenttel.baseline.error_rate": 0.01,
    })])
    derive = DerivePass()
    await derive.derive_tenant(isolated_test_tenant)

    writes = _Calls(storage.record_metrics_batch)
    saves = _Calls(storage.save_service)
    monkeypatch.setattr(storage, "record_metrics_batch", writes)
    monkeypatch.setattr(storage, "save_service", saves)

    await derive.derive_tenant(isolated_test_tenant)
    assert writes.calls == [] and saves.calls == []

    await telemetry_ingestion.ingest([_span(service, **{
        "agenttel.baseline.latency_p99_ms": 120.0, "agenttel.baseline.error_rate": 0.01,
    })])
    await derive.derive_tenant(isolated_test_tenant)
    [(rows,)] = writes.calls
    assert sorted(metric for (_, _, metric, _, _) in rows) == ["baseline_latency_p99_ms", "latency_p99_ms"]
    assert (await storage.get_metrics(service, "GET /items"))["latency_p99_ms"] == 120.0


async def test_derive_rewrites_everything_after_the_full_rewrite_interval(isolated_test_tenant, monkeypatch):
    service = _service()
    await telemetry_ingestion.ingest([_span(service, **{"agenttel.baseline.latency_p99_ms": 80.0})])

    async def only_this_tenant():
        return [isolated_test_tenant]

    monkeypatch.setattr(storage, "list_active_tenant_ids", only_this_tenant)
    derive = DerivePass()
    await derive.run_once()
    writes = _Calls(storage.record_metrics_batch)
    monkeypatch.setattr(storage, "record_metrics_batch", writes)

    await derive.run_once()
    assert writes.calls == []

    derive._full_at -= FULL_REWRITE_SEC
    await derive.run_once()
    assert len(writes.calls) == 1


async def test_derive_builds_topology_and_dependencies(isolated_test_tenant):
    service = _service()
    await telemetry_ingestion.ingest([_span(service, **{
        "agenttel.topology.tier": "critical",
        "agenttel.topology.team": "payments",
        "agenttel.dependency.targets": ["postgres"],
        "agenttel.dependency.postgres.latency_ms": 12.5,
        "agenttel.dependency.postgres.error_rate": 0.001,
    })])
    await DerivePass().derive_tenant(isolated_test_tenant)

    found = await storage.get_service(service)
    assert (found.tier, found.team) == ("critical", "payments")
    [dependency] = found.dependencies
    assert (dependency.target, dependency.avg_latency_ms, dependency.error_rate) == ("postgres", 12.5, 0.001)
    [operation] = await storage.get_operations(service)
    assert operation.last_seen is not None


async def test_a_store_outage_skips_the_pass_without_raising(isolated_test_tenant, monkeypatch, caplog):
    async def down(*args, **kwargs):
        raise TelemetryStoreUnavailableError("down")

    async def only_this_tenant():
        return [isolated_test_tenant]

    monkeypatch.setattr(telemetry_store.backend, "operation_activity", down)
    monkeypatch.setattr(storage, "list_active_tenant_ids", only_this_tenant)

    await DerivePass().run_once()

    assert "derive pass skipped tenant" in caplog.text


async def test_a_postgres_outage_listing_tenants_does_not_raise(monkeypatch, caplog):
    async def down():
        raise ConnectionError("postgres down")

    monkeypatch.setattr(storage, "list_active_tenant_ids", down)
    await DerivePass().run_once()
    assert "could not list tenants" in caplog.text


async def test_a_tier_the_sdk_has_and_the_platform_doesnt_is_background_from_first_sight(isolated_test_tenant):
    service = _service()
    await telemetry_ingestion.ingest([_span(service, **{"agenttel.topology.tier": "internal"})])
    assert (await storage.get_service(service)).tier == "background"  # ingest's first sight

    await DerivePass().derive_tenant(isolated_test_tenant)
    assert (await storage.get_service(service)).tier == "background"


async def test_first_sight_reads_decision_attributes_by_their_registry_names(isolated_test_tenant):
    service = _service()
    await telemetry_ingestion.ingest([_span(service, **{
        "agenttel.decision.fallback_available": True,
        "agenttel.decision.retryable": "false",  # how a store can hand a boolean back
        "agenttel.decision.idempotent": True,
        "agenttel.decision.escalation_level": "page",
        "agenttel.decision.runbook_url": "https://runbooks.example/x",
    })])
    [operation] = await storage.get_operations(service)
    assert operation.fallback_available is True
    assert operation.retryable is False
    assert operation.idempotent is True
    assert (operation.escalation_level, operation.runbook_url) == ("page", "https://runbooks.example/x")


async def test_first_sight_still_takes_the_old_fallback_key(isolated_test_tenant):
    service = _service()
    await telemetry_ingestion.ingest([_span(service, **{"agenttel.decision.fallback": "use cache"})])
    [operation] = await storage.get_operations(service)
    assert operation.fallback_available is True


async def test_a_dropped_capacity_key_reaches_no_metric_so_it_reads_as_no_data(isolated_test_tenant):
    """Absent, not 0: a utilisation of 0 would read as a healthy service."""
    service = _service()
    await telemetry_ingestion.ingest([_span(service, **{
        "agenttel.capacity.utilization": 0.97,
        "agenttel.capacity.queue_depth": 40,
        "agenttel.capacity.connections_active": 90,
        "agenttel.baseline.latency_p99_ms": 100.0,
    })])
    await DerivePass().derive_tenant(isolated_test_tenant)

    [operation] = await storage.get_operations(service)
    metrics = await storage.get_metrics(service, operation.name)
    assert metrics["latency_p99_ms"] == 100.0
    assert not [name for name in metrics if "capacity" in name]


def test_snapshot_values_ignore_capacity_and_split_the_slo_target():
    assert snapshot_values({"agenttel.capacity.utilization": 0.97, "agenttel.capacity.queue_depth": 7}) == {}
    assert snapshot_values({"agenttel.slo.target": 0.999}) == {"slo_availability_target": 0.999}
    assert snapshot_values({"agenttel.slo.target": 300}) == {"slo_latency_target_ms": 300.0}


def test_deploy_version_hash_is_stable_across_processes():
    assert deploy_version_hash("1.2.3") == float(zlib.crc32(b"1.2.3") % 2**31)
    assert deploy_version_hash("1.2.3") != deploy_version_hash("1.2.4")


def test_snapshot_values_use_service_version_when_the_sdk_sends_none():
    values = snapshot_values({"service.version": "2.0.0"})
    assert values == {"deploy_version_hash": deploy_version_hash("2.0.0")}
    assert snapshot_values({"agenttel.deployment.version": "3", "service.version": "2"})["deploy_version_hash"] == (
        deploy_version_hash("3")
    )



# --- logs and OTLP metrics -----------------------------------------------------------


def _logs_payload(service: str, *records: dict) -> dict:
    return {"resourceLogs": [{
        "resource": {"attributes": [
            {"key": "service.name", "value": {"stringValue": service}},
            {"key": "deployment.environment", "value": {"stringValue": "prod"}},
        ]},
        "scopeLogs": [{"logRecords": list(records)}],
    }]}


def _log(body: str, *, age: timedelta = timedelta(minutes=1), severity: str = "ERROR") -> dict:
    when = datetime.now(timezone.utc) - age
    return {
        "timeUnixNano": int(when.timestamp() * 1e9), "severityText": severity,
        "body": {"stringValue": body}, "traceId": "trace-log-1",
        "attributes": [{"key": "user.id", "value": {"stringValue": "u1"}}],
    }


def _metrics_payload(service: str, name: str, value: float, *, age: timedelta = timedelta(minutes=1)) -> dict:
    when = datetime.now(timezone.utc) - age
    return {"resourceMetrics": [{
        "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service}}]},
        "scopeMetrics": [{"metrics": [{"name": name, "gauge": {"dataPoints": [{
            "asDouble": value, "timeUnixNano": int(when.timestamp() * 1e9),
            "attributes": [{"key": "http.route", "value": {"stringValue": "/items"}},
                           {"key": "http.request.method", "value": {"stringValue": "GET"}}],
        }]}}]}],
    }]}


async def test_logs_round_trip_through_the_store(client: AsyncClient, isolated_test_tenant):
    service = _service()
    response = await client.post("/v1/logs", json=_logs_payload(service, _log("payment failed")))
    assert response.status_code == 200 and response.json()["data"]["processed"] == 1

    [log] = await telemetry_store.search_logs(isolated_test_tenant, LogQuery(service_name=service))
    assert (log.body, log.severity_text, log.severity_number, log.trace_id) == (
        "payment failed", "ERROR", 17, "trace-log-1",
    )
    assert log.attributes == {"user.id": "u1"}
    assert log.resource_attributes == {"deployment.environment": "prod"}


async def test_old_logs_are_reported_as_partial_success(client: AsyncClient):
    service = _service()
    old = timedelta(days=settings.retention_event_days + 1)
    body = (await client.post("/v1/logs", json=_logs_payload(service, _log("old", age=old), _log("new")))).json()
    assert (body["data"]["processed"], body["data"]["rejected"]) == (1, 1)
    assert body["partialSuccess"]["rejectedLogRecords"] == 1


async def test_log_events_reach_agents_only_once_stored(client: AsyncClient, monkeypatch):
    got = []

    async def sink(event):
        got.append(event)

    async def down(*args, **kwargs):
        raise TelemetryStoreUnavailableError("down")

    monkeypatch.setattr(ingest_events, "_sink", sink)
    payload = _logs_payload(_service(), _log("agenttel.slo.budget_alert: burning fast", severity="WARN"))

    monkeypatch.setattr(telemetry_store.backend, "write_logs", down)
    assert (await client.post("/v1/logs", json=payload)).status_code == 503
    assert got == []

    monkeypatch.undo()
    monkeypatch.setattr(ingest_events, "_sink", sink)
    assert (await client.post("/v1/logs", json=payload)).status_code == 200
    assert [e.event_type for e in got] == [EventType.BUDGET_ZONE_CHANGED]


async def test_otlp_metrics_go_to_the_store_and_the_snapshot_through_derive(
    client: AsyncClient, isolated_test_tenant,
):
    service = _service()
    response = await client.post("/v1/metrics", json=_metrics_payload(service, "queue.depth", 42.0))
    assert response.status_code == 200 and response.json()["data"]["processed"] == 1
    assert await storage.get_metrics(service, "GET /items") is None  # ingest writes telemetry only

    now = datetime.now(timezone.utc)
    [bucket] = await telemetry_store.metric_series(
        isolated_test_tenant, service, "GET /items", "queue.depth", now - timedelta(minutes=10), now,
        timedelta(minutes=10),
    )
    assert bucket.sum == 42.0

    await DerivePass().derive_tenant(isolated_test_tenant)
    assert (await storage.get_metrics(service, "GET /items"))["queue.depth"] == 42.0


async def test_old_metric_points_are_reported_as_partial_success(client: AsyncClient):
    old = timedelta(days=settings.retention_raw_days + 1)
    body = (await client.post("/v1/metrics", json=_metrics_payload(_service(), "m", 1.0, age=old))).json()
    assert (body["data"]["processed"], body["data"]["rejected"]) == (0, 1)
    assert body["partialSuccess"]["rejectedDataPoints"] == 1


@pytest.mark.parametrize("days", [0, 1])
async def test_zero_days_takes_in_telemetry_of_any_age_and_one_day_drops_older(client: AsyncClient, monkeypatch, days):
    """A retention setting of 0 keeps what it covers forever, so ingest takes in spans, logs and metric
    points of any age; at 1 day, what's older is reported as partial success."""
    for setting in ("retention_raw_days", "retention_event_days"):
        monkeypatch.setattr(settings, setting, days)
    service, old = _service(), timedelta(days=40)
    spans = await client.post("/api/ingest/spans", json={"spans": [
        {**_span(service), "end_time": (datetime.now(timezone.utc) - old).isoformat()},
    ]})
    logs = await client.post("/v1/logs", json=_logs_payload(service, _log("old", age=old)))
    points = await client.post("/v1/metrics", json=_metrics_payload(service, "m", 1.0, age=old))
    rejected = 0 if days == 0 else 1
    assert [response.json()["data"]["rejected"] for response in (spans, logs, points)] == [rejected] * 3


async def test_derive_leaves_server_computed_values_to_the_aggregator(isolated_test_tenant, monkeypatch):
    from agenttel_server.models.telemetry_store import MetricPoint

    service = _service()
    now = datetime.now(timezone.utc)
    await telemetry_store.write_metric_points(isolated_test_tenant, [
        MetricPoint(service_name=service, operation_name="op", metric_name="computed_error_rate",
                    timestamp=now, value=0.5),
        MetricPoint(service_name=service, operation_name="op", metric_name="queue_depth", timestamp=now, value=3.0),
    ])
    writes = _Calls(storage.record_metrics_batch)
    monkeypatch.setattr(storage, "record_metrics_batch", writes)
    await DerivePass().derive_tenant(isolated_test_tenant)
    [(rows,)] = writes.calls
    assert [metric for (_, _, metric, _, _) in rows] == ["queue_depth"]


async def test_an_unreadable_operation_list_is_not_cached(isolated_test_tenant, monkeypatch):
    service = _service()
    real = storage.get_operations
    failed = []

    async def flaky(name):
        if not failed:
            failed.append(name)
            raise ConnectionError("postgres blip")
        return await real(name)

    monkeypatch.setattr(storage, "get_operations", flaky)
    await telemetry_ingestion.ingest([_span(service, "op-a")])
    assert failed == [service]
    assert (isolated_test_tenant, service) not in telemetry_ingestion._operation_names  # not "nothing known" forever
    await telemetry_ingestion.ingest([_span(service, "op-b")])
    assert (isolated_test_tenant, service) in telemetry_ingestion._operation_names



async def test_one_discovery_warning_per_request_while_postgres_is_down(monkeypatch, caplog):
    async def down(*args, **kwargs):
        raise ConnectionError("postgres down")

    monkeypatch.setattr(service_discovery, "discover_service", down)
    service = _service()
    await telemetry_ingestion.ingest([_span(service, f"op-{i}") for i in range(20)])
    first = [r for r in caplog.records if "discovery of" in r.getMessage()]
    rest = [r for r in caplog.records if "more spans in this request" in r.getMessage()]
    assert len(first) == 1 and len(rest) == 1 and "19 more" in rest[0].getMessage()


async def test_an_infinite_sample_rate_never_breaks_budgets(isolated_test_tenant):
    import math

    service = _service()
    await telemetry_ingestion.ingest([
        {**_span(service), "status_code": 500, "attributes": {"SampleRate": float("inf")}},
        _span(service),
    ])
    bucket = await _window(isolated_test_tenant, service, "GET /items")
    assert math.isfinite(bucket.total) and bucket.total == 2.0  # the bad rate counts once


async def test_health_detail_reports_the_telemetry_store(client: AsyncClient, monkeypatch):
    from agenttel_server.models.telemetry_store import StoreHealth

    body = (await client.get("/api/health/detail")).json()
    assert body["telemetry_store"]["status"] == "connected"

    async def down():
        return StoreHealth(ok=False, backend="clickhouse", detail="ClickHouse unavailable")

    monkeypatch.setattr(telemetry_store.backend, "health", down)
    body = (await client.get("/api/health/detail")).json()
    assert body["telemetry_store"] == {"status": "unavailable", "backend": "clickhouse"}
    assert body["status"] == "degraded"



async def test_an_sdk_services_resource_topology_sets_its_tier_and_dependencies(isolated_test_tenant):
    """The Java SDK puts tier and dependencies on the resource only: the service was
    always tier "standard", with no edges on the Topology page."""
    service = _service()
    await telemetry_ingestion.ingest([{
        **_span(service),
        "resource_attributes": {
            "agenttel.topology.tier": "critical",
            "agenttel.topology.dependencies": '[{"name":"payment-service","type":"internal_service"}]',
        },
    }])

    discovered = await storage.get_service(service)
    assert discovered.tier == "critical"
    assert [d.target for d in discovered.dependencies] == ["payment-service"]



async def test_resource_arrays_arrive_as_json_so_their_dependencies_parse(client: AsyncClient, isolated_test_tenant):
    """An OTLP array on the resource was flattened with str(): "['payments', 'postgres']",
    which parsed into names like "['payments'"."""
    service = _service()
    start = time.time_ns() - 60_000_000_000
    response = await client.post("/v1/traces", json={"resourceSpans": [{
        "resource": {"attributes": [
            {"key": "service.name", "value": {"stringValue": service}},
            {"key": "agenttel.topology.dependencies", "value": {"arrayValue": {"values": [
                {"stringValue": "payments"}, {"stringValue": "postgres"},
            ]}}},
        ]},
        "scopeSpans": [{"spans": [{
            "name": "GET /items", "traceId": uuid.uuid4().hex, "spanId": uuid.uuid4().hex[:16],
            "kind": 2, "startTimeUnixNano": start, "endTimeUnixNano": start + 10_000_000,
        }]}],
    }]})
    assert response.status_code == 200

    discovered = await storage.get_service(service)
    assert sorted(d.target for d in discovered.dependencies) == ["payments", "postgres"]
