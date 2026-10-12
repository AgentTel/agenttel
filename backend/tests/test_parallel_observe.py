"""Tests for the parallel metric-fetching helper used by agent observe() methods."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agenttel_server.agents.parallel import gather_operation_metrics

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_service(name: str, tier: str = "standard") -> SimpleNamespace:
    return SimpleNamespace(name=name, tier=tier)


def _make_operation(name: str) -> SimpleNamespace:
    return SimpleNamespace(name=name)


# ---------------------------------------------------------------------------
# Basic behaviour
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_empty_services_returns_empty_list():
    result = await gather_operation_metrics(
        services=[],
        get_operations=AsyncMock(),
        get_metrics=AsyncMock(),
    )
    assert result == []


@pytest.mark.asyncio
async def test_services_with_no_operations():
    get_ops = AsyncMock(return_value=[])
    get_metrics = AsyncMock()

    result = await gather_operation_metrics(
        services=[_make_service("svc-a")],
        get_operations=get_ops,
        get_metrics=get_metrics,
    )

    assert result == []
    get_ops.assert_awaited_once_with("svc-a")
    get_metrics.assert_not_awaited()


@pytest.mark.asyncio
async def test_single_service_single_operation():
    get_ops = AsyncMock(return_value=[_make_operation("GET /health")])
    get_metrics = AsyncMock(return_value={"error_rate": 0.01, "latency_p99_ms": 42})

    result = await gather_operation_metrics(
        services=[_make_service("api", tier="critical")],
        get_operations=get_ops,
        get_metrics=get_metrics,
    )

    assert len(result) == 1
    entry = result[0]
    assert entry["service"] == "api"
    assert entry["service_tier"] == "critical"
    assert entry["operation"] == "GET /health"
    assert entry["error_rate"] == 0.01
    assert entry["latency_p99_ms"] == 42


@pytest.mark.asyncio
async def test_multiple_services_multiple_operations():
    ops = {
        "svc-a": [_make_operation("op1"), _make_operation("op2")],
        "svc-b": [_make_operation("op3")],
    }
    metrics = {
        ("svc-a", "op1"): {"error_rate": 0.01},
        ("svc-a", "op2"): {"error_rate": 0.02},
        ("svc-b", "op3"): {"error_rate": 0.03},
    }

    async def get_ops(svc_name):
        return ops[svc_name]

    async def get_met(svc_name, op_name):
        return metrics.get((svc_name, op_name))

    result = await gather_operation_metrics(
        services=[_make_service("svc-a"), _make_service("svc-b")],
        get_operations=get_ops,
        get_metrics=get_met,
    )

    assert len(result) == 3
    services_in_result = {r["service"] for r in result}
    assert services_in_result == {"svc-a", "svc-b"}


@pytest.mark.asyncio
async def test_results_include_service_and_operation_metadata():
    get_ops = AsyncMock(return_value=[_make_operation("checkout")])
    get_metrics = AsyncMock(return_value={"throughput_rpm": 100})

    result = await gather_operation_metrics(
        services=[_make_service("payments", tier="critical")],
        get_operations=get_ops,
        get_metrics=get_metrics,
    )

    assert len(result) == 1
    entry = result[0]
    assert "service" in entry
    assert "service_tier" in entry
    assert "operation" in entry
    assert entry["service"] == "payments"
    assert entry["service_tier"] == "critical"
    assert entry["operation"] == "checkout"
    assert entry["throughput_rpm"] == 100


# ---------------------------------------------------------------------------
# None filtering
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_none_metrics_are_filtered_out():
    """Operations where get_metrics returns None should not appear in output."""
    ops = [_make_operation("op-good"), _make_operation("op-bad")]
    get_ops = AsyncMock(return_value=ops)

    async def get_met(svc, op):
        if op == "op-good":
            return {"error_rate": 0.0}
        return None

    result = await gather_operation_metrics(
        services=[_make_service("svc")],
        get_operations=get_ops,
        get_metrics=get_met,
    )

    assert len(result) == 1
    assert result[0]["operation"] == "op-good"


@pytest.mark.asyncio
async def test_all_none_metrics_returns_empty():
    get_ops = AsyncMock(return_value=[_make_operation("op1")])
    get_metrics = AsyncMock(return_value=None)

    result = await gather_operation_metrics(
        services=[_make_service("svc")],
        get_operations=get_ops,
        get_metrics=get_metrics,
    )

    assert result == []


# ---------------------------------------------------------------------------
# Metric fields are merged correctly
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_metric_fields_merged_into_result():
    get_ops = AsyncMock(return_value=[_make_operation("op")])
    get_metrics = AsyncMock(return_value={
        "error_rate": 0.05,
        "latency_p99_ms": 200,
        "latency_p50_ms": 50,
        "throughput_rpm": 1000,
        "baseline_error_rate": 0.01,
    })

    result = await gather_operation_metrics(
        services=[_make_service("svc")],
        get_operations=get_ops,
        get_metrics=get_metrics,
    )

    entry = result[0]
    assert entry["error_rate"] == 0.05
    assert entry["latency_p99_ms"] == 200
    assert entry["latency_p50_ms"] == 50
    assert entry["throughput_rpm"] == 1000
    assert entry["baseline_error_rate"] == 0.01


# ---------------------------------------------------------------------------
# Concurrency limiting
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_semaphore_limits_concurrency():
    """Verify that at most max_concurrency fetches run simultaneously."""
    max_concurrency = 3
    peak_concurrent = 0
    current_concurrent = 0
    lock = asyncio.Lock()

    async def counting_get_metrics(svc, op):
        nonlocal peak_concurrent, current_concurrent
        async with lock:
            current_concurrent += 1
            if current_concurrent > peak_concurrent:
                peak_concurrent = current_concurrent
        await asyncio.sleep(0.01)
        async with lock:
            current_concurrent -= 1
        return {"value": 1}

    services = [_make_service(f"svc-{i}") for i in range(2)]
    ops_per_svc = [_make_operation(f"op-{j}") for j in range(5)]
    get_ops = AsyncMock(return_value=ops_per_svc)

    result = await gather_operation_metrics(
        services=services,
        get_operations=get_ops,
        get_metrics=counting_get_metrics,
        max_concurrency=max_concurrency,
    )

    assert len(result) == 10  # 2 services * 5 ops
    assert peak_concurrent <= max_concurrency


@pytest.mark.asyncio
async def test_default_concurrency_allows_many_parallel():
    """With default max_concurrency=20, more than 3 can run in parallel."""
    peak_concurrent = 0
    current_concurrent = 0
    lock = asyncio.Lock()

    async def counting_get_metrics(svc, op):
        nonlocal peak_concurrent, current_concurrent
        async with lock:
            current_concurrent += 1
            if current_concurrent > peak_concurrent:
                peak_concurrent = current_concurrent
        await asyncio.sleep(0.01)
        async with lock:
            current_concurrent -= 1
        return {"value": 1}

    services = [_make_service(f"svc-{i}") for i in range(5)]
    ops = [_make_operation(f"op-{j}") for j in range(5)]
    get_ops = AsyncMock(return_value=ops)

    result = await gather_operation_metrics(
        services=services,
        get_operations=get_ops,
        get_metrics=counting_get_metrics,
    )

    assert len(result) == 25
    # With 25 tasks and default concurrency of 20, peak should be > 1
    assert peak_concurrent > 1


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_preserves_order_of_services():
    """Results should be in the same order as the input services/operations."""
    svcs = [_make_service("alpha"), _make_service("beta")]

    async def get_ops(svc_name):
        return [_make_operation(f"{svc_name}_op")]

    async def get_met(svc_name, op_name):
        return {"svc": svc_name}

    result = await gather_operation_metrics(
        services=svcs,
        get_operations=get_ops,
        get_metrics=get_met,
    )

    assert result[0]["service"] == "alpha"
    assert result[1]["service"] == "beta"
