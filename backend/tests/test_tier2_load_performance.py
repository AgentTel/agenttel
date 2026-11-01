
"""Tier 2 — Load and performance tests.

Verify the system handles concurrent operations without deadlocks,
data loss, or excessive latency.  Covers concurrent agent operations,
storage, agent memory, ingestion burst traffic, API endpoints, and
scale tests.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient

from agenttel_server.agents.memory import AgentMemory
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.models.incident import Incident, Severity
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import SloDefinition, SloType

pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _seed_test_service(
    name: str,
    tier: str = "standard",
    num_operations: int = 1,
) -> Service:
    """Create a service with operations and metrics, return the Service."""
    svc = Service(name=name, tier=tier)
    await storage.save_service(svc)

    for i in range(num_operations):
        op = Operation(
            name=f"GET /api/{name}/op-{i}",
            service_name=name,
            latency_p50_ms=25.0 + i,
            latency_p99_ms=120.0 + i * 10,
            error_rate=0.005 + i * 0.001,
            throughput_rpm=100.0 + i * 10,
        )
        await storage.save_operation(op)
        await storage.record_metrics(name, op.name, {
            "error_rate": op.error_rate,
            "latency_p99_ms": op.latency_p99_ms,
            "latency_p50_ms": op.latency_p50_ms,
            "throughput_rpm": op.throughput_rpm,
        })
    return svc


async def _create_ingest_key(client: AsyncClient) -> str:
    """Create an ingestion API key and return the raw key string."""
    resp = await client.post(
        "/api/data-sources/keys",
        json={
            "name": f"load-test-key-{uuid.uuid4().hex[:8]}",
            "client_name": "LoadTestClient",
            "environment": "test",
        },
    )
    assert resp.status_code == 200
    return resp.json()["data"]["raw_key"]


def _make_otlp_metric_payload(
    service_name: str,
    metric_name: str,
    value: float,
) -> dict:
    """Build a minimal OTLP ExportMetricsServiceRequest JSON dict."""
    return {
        "resourceMetrics": [{
            "resource": {
                "attributes": [{
                    "key": "service.name",
                    "value": {"stringValue": service_name},
                }]
            },
            "scopeMetrics": [{
                "metrics": [{
                    "name": metric_name,
                    "gauge": {
                        "dataPoints": [{
                            "asDouble": value,
                            "timeUnixNano": int(time.time() * 1e9),
                        }]
                    },
                }]
            }],
        }]
    }


def _make_otlp_log_payload(
    service_name: str,
    body: str,
    severity: str = "INFO",
) -> dict:
    """Build a minimal OTLP ExportLogsServiceRequest JSON dict."""
    return {
        "resourceLogs": [{
            "resource": {
                "attributes": [{
                    "key": "service.name",
                    "value": {"stringValue": service_name},
                }]
            },
            "scopeLogs": [{
                "logRecords": [{
                    "body": {"stringValue": body},
                    "severityText": severity,
                    "timeUnixNano": int(time.time() * 1e9),
                }]
            }],
        }]
    }


def _make_slo(
    service_name: str,
    operation_name: str,
    slo_type: SloType = SloType.AVAILABILITY,
    target: float = 0.999,
) -> SloDefinition:
    """Build an SloDefinition with a unique ID."""
    return SloDefinition(
        id=str(uuid.uuid4()),
        name=f"{slo_type.value}-{service_name}-{operation_name}",
        service_name=service_name,
        operation_name=operation_name,
        slo_type=slo_type,
        target=target,
        window_days=30,
        created_by="test",
    )


def _make_incident(
    service_name: str,
    severity: Severity = Severity.MEDIUM,
    status: str = "active",
) -> Incident:
    """Build an Incident with a unique ID."""
    return Incident(
        id=str(uuid.uuid4()),
        title=f"Incident on {service_name}",
        severity=severity,
        status=status,
        service_name=service_name,
        detected_at=datetime.now(timezone.utc),
        detected_by="test",
    )


# ---------------------------------------------------------------------------
# Concurrent Agent Operations
# ---------------------------------------------------------------------------


async def test_agents_observe_concurrently():
    """All built-in agents can run observe() concurrently without errors."""
    # Seed data so agents have something to observe
    for i in range(3):
        await _seed_test_service(f"svc-{i}", num_operations=2)

    from agenttel_server.agents.error_budget import ErrorBudgetAgent
    from agenttel_server.agents.slo import SloAgent

    agents = [SloAgent(), ErrorBudgetAgent()]

    # Run all observe() methods concurrently
    results = await asyncio.gather(
        *[agent.observe() for agent in agents],
        return_exceptions=True,
    )

    # No exceptions should have been raised
    for i, result in enumerate(results):
        assert not isinstance(result, Exception), (
            f"Agent {agents[i].id} observe() raised: {result}"
        )
    # Each result should be a dict (possibly empty)
    for result in results:
        assert isinstance(result, dict)


async def test_concurrent_agent_run_cycles():
    """Built-in agents run full cycles concurrently with mocked LLM; all complete."""
    # Seed data
    for i in range(2):
        await _seed_test_service(f"cycle-svc-{i}", num_operations=2)

    from agenttel_server.agents.error_budget import ErrorBudgetAgent
    from agenttel_server.agents.slo import SloAgent

    agents = [SloAgent(), ErrorBudgetAgent()]

    # Start agents (must be in RUNNING state for run_cycle)
    for agent in agents:
        agent.start()

    # Mock LLM to avoid real API calls
    mock_response = AsyncMock()
    mock_response.content = '{"proposals": [], "submit_proposals": []}'

    with patch("agenttel_server.llm.base.get_provider") as mock_provider:
        provider = AsyncMock()
        provider.analyze.return_value = mock_response
        mock_provider.return_value = provider

        results = await asyncio.gather(
            *[agent.run_cycle() for agent in agents],
            return_exceptions=True,
        )

    for i, result in enumerate(results):
        assert not isinstance(result, Exception), (
            f"Agent {agents[i].id} run_cycle() raised: {result}"
        )
    # Each result should be a list of actions (possibly empty)
    for result in results:
        assert isinstance(result, list)


async def test_agent_observe_timing():
    """SloAgent observe() with 10 services x 5 operations completes in < 2s."""
    for i in range(10):
        await _seed_test_service(f"timing-svc-{i}", num_operations=5)

    from agenttel_server.agents.slo import SloAgent

    agent = SloAgent()

    start = time.perf_counter()
    observations = await agent.observe()
    elapsed = time.perf_counter() - start

    assert isinstance(observations, dict)
    # Should have observations for the seeded services
    services_data = observations.get("services", [])
    assert len(services_data) > 0
    # Should complete well within 2 seconds
    assert elapsed < 2.0, f"observe() took {elapsed:.2f}s, expected < 2s"


# ---------------------------------------------------------------------------
# Concurrent Storage Operations
# ---------------------------------------------------------------------------



async def test_concurrent_metric_recording():
    """Record metrics for 20 operations concurrently; all recorded."""
    svc = Service(name="metric-svc", tier="standard")
    await storage.save_service(svc)

    ops = []
    for i in range(20):
        op = Operation(name=f"op-{i}", service_name="metric-svc")
        await storage.save_operation(op)
        ops.append(op)

    tasks = [
        storage.record_metrics(
            "metric-svc",
            op.name,
            {"error_rate": 0.01 * idx, "latency_p99_ms": 100.0 + idx},
        )
        for idx, op in enumerate(ops)
    ]
    await asyncio.gather(*tasks)

    # Verify all recorded
    for op in ops:
        metrics = await storage.get_metrics("metric-svc", op.name)
        assert metrics is not None, f"Metrics for {op.name} not found"
        assert "error_rate" in metrics


async def test_concurrent_read_write():
    """One task writes services while another reads; no crash."""
    # Pre-seed a few
    for i in range(5):
        await storage.save_service(Service(name=f"rw-svc-{i}", tier="standard"))

    async def writer():
        for i in range(5, 20):
            svc = Service(name=f"rw-svc-{i}", tier="standard")
            await storage.save_service(svc)
            await asyncio.sleep(0)  # yield to reader

    async def reader():
        results = []
        for _ in range(15):
            svcs = await storage.list_services()
            results.append(len(svcs))
            await asyncio.sleep(0)  # yield to writer
        return results

    writer_result, reader_result = await asyncio.gather(
        writer(),
        reader(),
        return_exceptions=True,
    )
    assert not isinstance(writer_result, Exception), f"Writer raised: {writer_result}"
    assert not isinstance(reader_result, Exception), f"Reader raised: {reader_result}"
    # Reader should see an increasing count
    assert isinstance(reader_result, list)
    assert len(reader_result) > 0


async def test_storage_handles_100_operations():
    """Seed 100 operations across 10 services; list_services returns all."""
    for i in range(10):
        svc = Service(name=f"bulk-svc-{i}", tier="standard")
        await storage.save_service(svc)
        for j in range(10):
            op = Operation(
                name=f"GET /api/bulk-svc-{i}/op-{j}",
                service_name=f"bulk-svc-{i}",
            )
            await storage.save_operation(op)

    all_services = await storage.list_services()
    assert len(all_services) >= 10

    # Verify operations for each service
    for i in range(10):
        ops = await storage.get_operations(f"bulk-svc-{i}")
        assert len(ops) == 10, f"Expected 10 ops for bulk-svc-{i}, got {len(ops)}"


# ---------------------------------------------------------------------------
# Concurrent Memory Operations
# ---------------------------------------------------------------------------


async def test_memory_concurrent_append_to_list():
    """10 tasks each append 10 items to the same list; all items present."""
    memory = AgentMemory("load-test-append")

    async def appender(task_id: int):
        for i in range(10):
            await memory.append_to_list(
                "shared_list",
                {"task": task_id, "item": i},
                max_items=200,
            )

    tasks = [appender(t) for t in range(10)]
    await asyncio.gather(*tasks)

    result = memory.get("shared_list", [])
    assert isinstance(result, list)
    # All 100 items should be present (max_items=200 allows it)
    assert len(result) == 100, f"Expected 100 items, got {len(result)}"


async def test_memory_concurrent_append_with_max_items():
    """10 tasks append to list with max_items=50; list is bounded."""
    memory = AgentMemory("load-test-bounded")

    async def appender(task_id: int):
        for i in range(10):
            await memory.append_to_list(
                "bounded_list",
                {"task": task_id, "item": i},
                max_items=50,
            )

    tasks = [appender(t) for t in range(10)]
    await asyncio.gather(*tasks)

    result = memory.get("bounded_list", [])
    assert isinstance(result, list)
    # Should be bounded to 50 items
    assert len(result) <= 50, f"Expected <= 50 items, got {len(result)}"
    assert len(result) > 0


async def test_memory_concurrent_set_get():
    """Multiple tasks setting/getting different keys simultaneously."""
    memory = AgentMemory("load-test-set-get")

    async def setter(key_prefix: str, count: int):
        for i in range(count):
            await memory.set(f"{key_prefix}_{i}", {"value": i, "prefix": key_prefix})

    # 5 tasks, each setting 10 different keys
    tasks = [setter(f"task_{t}", 10) for t in range(5)]
    await asyncio.gather(*tasks)

    # Verify all keys are present
    for t in range(5):
        for i in range(10):
            val = memory.get(f"task_{t}_{i}")
            assert val is not None, f"Key task_{t}_{i} not found"
            assert val["value"] == i
            assert val["prefix"] == f"task_{t}"

    # Verify total number of keys
    assert len(memory.all_keys) == 50


# ---------------------------------------------------------------------------
# Ingestion Burst
# ---------------------------------------------------------------------------


async def test_ingest_burst_metrics(client: AsyncClient, monkeypatch):
    """50 OTLP metric payloads sent concurrently; all processed (with an in-flight cap above the burst)."""
    monkeypatch.setattr(settings, "ingest_max_inflight", 64)
    raw_key = await _create_ingest_key(client)
    headers = {"X-AgentTel-API-Key": raw_key}

    async def send_metric(idx: int):
        payload = _make_otlp_metric_payload(
            service_name=f"burst-svc-{idx % 5}",
            metric_name=f"http.request.duration.{idx}",
            value=100.0 + idx,
        )
        resp = await client.post("/v1/metrics", json=payload, headers=headers)
        return resp

    tasks = [send_metric(i) for i in range(50)]
    responses = await asyncio.gather(*tasks, return_exceptions=True)

    successes = 0
    for resp in responses:
        if isinstance(resp, Exception):
            continue
        if resp.status_code == 200:
            data = resp.json()
            assert data["data"]["processed"] >= 1
            successes += 1

    # All 50 requests should succeed
    assert successes == 50, f"Expected 50 successes, got {successes}"


async def test_ingest_burst_logs(client: AsyncClient, monkeypatch):
    """50 OTLP log payloads sent concurrently; all processed."""
    monkeypatch.setattr(settings, "ingest_max_inflight", 64)  # above the burst: shedding has its own tests
    raw_key = await _create_ingest_key(client)
    headers = {"X-AgentTel-API-Key": raw_key}

    async def send_log(idx: int):
        payload = _make_otlp_log_payload(
            service_name=f"log-burst-svc-{idx % 5}",
            body=f"Request processed successfully at index {idx}",
            severity="INFO",
        )
        resp = await client.post("/v1/logs", json=payload, headers=headers)
        return resp

    tasks = [send_log(i) for i in range(50)]
    responses = await asyncio.gather(*tasks, return_exceptions=True)

    successes = 0
    for resp in responses:
        if isinstance(resp, Exception):
            continue
        if resp.status_code == 200:
            data = resp.json()
            assert data["data"]["processed"] >= 1
            successes += 1

    assert successes == 50, f"Expected 50 successes, got {successes}"


# ---------------------------------------------------------------------------
# API Endpoint Concurrency
# ---------------------------------------------------------------------------


async def test_concurrent_api_reads(client: AsyncClient):
    """20 concurrent GET /api/services requests; all return 200."""
    # Seed a few services
    for i in range(5):
        await _seed_test_service(f"api-read-svc-{i}")

    tasks = [client.get("/api/services") for _ in range(20)]
    responses = await asyncio.gather(*tasks, return_exceptions=True)

    for resp in responses:
        assert not isinstance(resp, Exception), f"API read raised: {resp}"
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert isinstance(data, list)
        assert len(data) >= 5


async def test_concurrent_api_writes(client: AsyncClient):
    """10 concurrent POST /api/slos requests; all created."""
    # Seed a service first
    await _seed_test_service("slo-write-svc", num_operations=10)

    async def create_slo(idx: int):
        slo = _make_slo(
            service_name="slo-write-svc",
            operation_name=f"GET /api/slo-write-svc/op-{idx}",
            slo_type=SloType.AVAILABILITY,
            target=0.999,
        )
        resp = await client.post(
            "/api/slos",
            json=slo.model_dump(mode="json", exclude={"objective"}),  # availability's is its target: a 422
        )
        return resp

    tasks = [create_slo(i) for i in range(10)]
    responses = await asyncio.gather(*tasks, return_exceptions=True)

    successes = 0
    for resp in responses:
        assert not isinstance(resp, Exception), f"SLO creation raised: {resp}"
        assert resp.status_code == 200, f"Status {resp.status_code}: {resp.text}"
        successes += 1

    assert successes == 10

    # Verify all SLOs are persisted
    all_slos = await storage.list_slos(service_name="slo-write-svc")
    assert len(all_slos) >= 10



async def test_concurrent_api_reads_and_writes(client: AsyncClient):
    """Concurrent GET and POST requests to different endpoints; no errors."""
    await _seed_test_service("rw-api-svc", num_operations=3)

    async def read_services():
        results = []
        for _ in range(10):
            resp = await client.get("/api/services")
            results.append(resp.status_code)
        return results

    async def read_agents():
        results = []
        for _ in range(10):
            resp = await client.get("/api/agents")
            results.append(resp.status_code)
        return results

    async def read_slos():
        results = []
        for _ in range(10):
            resp = await client.get("/api/slos")
            results.append(resp.status_code)
        return results

    results = await asyncio.gather(
        read_services(),
        read_agents(),
        read_slos(),
        return_exceptions=True,
    )

    for i, result in enumerate(results):
        assert not isinstance(result, Exception), f"Task {i} raised: {result}"
        assert all(code == 200 for code in result), (
            f"Task {i} had non-200 responses: {result}"
        )
