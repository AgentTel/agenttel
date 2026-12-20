"""Server-side error rate: per-minute counters, Redis flush and computed_error_rate."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.platform.redis_client import redis_client
from agenttel_server.platform.telemetry import error_counters
from agenttel_server.platform.telemetry import sketch_aggregator as aggregator_module
from agenttel_server.platform.telemetry.error_counters import error_counter_store
from agenttel_server.platform.telemetry.ingestion import telemetry_ingestion
from agenttel_server.platform.telemetry.sketch_aggregator import (
    SketchAggregator,
    _counter_key,
    sketch_aggregator,
)
from agenttel_server.platform.telemetry.sketches import (
    SketchKey,
    current_minute_bucket,
    sketch_store,
)


@pytest.fixture(autouse=True)
def _clean_stores():
    error_counter_store.clear()
    sketch_store._sketches.clear()
    sketch_store._tenant_counts.clear()
    sketch_store._last_warning_at.clear()
    yield
    error_counter_store.clear()
    sketch_store._sketches.clear()
    sketch_store._tenant_counts.clear()


@pytest.fixture
async def _redis_clean():
    initialized_here = False
    if not redis_client.configured:
        await redis_client.initialize(settings.redis_url)
        initialized_here = True
    with contextlib.suppress(Exception):
        async for k in redis_client.client.scan_iter(match="errcount*", count=200):
            await redis_client.client.delete(k)
    yield
    if initialized_here:
        with contextlib.suppress(Exception):
            await redis_client.close()
        redis_client._client = None


def _add(tenant: str, svc: str, op: str, bucket: int, total: int, errors: int) -> None:
    for i in range(total):
        error_counter_store.add(tenant, svc, op, bucket, i < errors)


def _local(tenant: str, svc: str, op: str, oldest: int) -> tuple[float, float]:
    """(total, errors) this process holds for one operation."""
    return error_counter_store.counts_by_operation(oldest).get((tenant, svc, op), (0, 0))


async def _error_rate(svc: str, op: str) -> float | None:
    return (await storage.get_metrics(svc, op)).get("computed_error_rate")


# --- the store ---------------------------------------------------------------


def test_store_counts_totals_and_errors_per_minute():
    now = current_minute_bucket()
    _add("t", "svc", "op", now - 1, total=10, errors=3)
    _add("t", "svc", "op", now, total=5, errors=1)
    assert error_counter_store.closed_buckets(now) == [SketchKey("t", "svc", "op", now - 1)]
    assert _local("t", "svc", "op", now - 5) == (15, 4)
    assert error_counter_store.pop(SketchKey("t", "svc", "op", now - 1)) == (10, 3)
    assert _local("t", "svc", "op", now - 5) == (5, 1)


def test_store_respects_the_tenant_cap(monkeypatch):
    monkeypatch.setattr(error_counters, "PER_TENANT_SKETCH_CAP", 2)
    now = current_minute_bucket()
    assert error_counter_store.add("t", "svc", "a", now, False)
    assert error_counter_store.add("t", "svc", "b", now, False)
    assert not error_counter_store.add("t", "svc", "c", now, True)  # new key over the cap
    assert error_counter_store.add("t", "svc", "a", now, True)  # existing keys still count


# --- flush + aggregate --------------------------------------------------------


async def test_1000_spans_with_20_errors_over_3_minutes_give_2_percent(_redis_clean, monkeypatch):
    tenant = get_tenant_id()
    now = current_minute_bucket()
    # The flush must see the same minute, or it takes the current one as ended too.
    monkeypatch.setattr(aggregator_module, "current_minute_bucket", lambda: now)
    _add(tenant, "svc-err", "op-err", now - 3, total=400, errors=8)
    _add(tenant, "svc-err", "op-err", now - 2, total=300, errors=6)
    _add(tenant, "svc-err", "op-err", now - 1, total=200, errors=4)
    _add(tenant, "svc-err", "op-err", now, total=100, errors=2)  # current minute, unflushed

    await sketch_aggregator._flush_once()
    assert _local(tenant, "svc-err", "op-err", now - 5) == (100, 2)
    await sketch_aggregator._aggregate_once()

    assert await _error_rate("svc-err", "op-err") == pytest.approx(0.02)
    assert (await storage.get_metrics("svc-err", "op-err"))["computed_span_count"] == 1000


async def test_two_instances_sum_into_one_rate(_redis_clean):
    """Each instance flushes its own counts for the same minute; HINCRBY adds them up."""
    tenant = get_tenant_id()
    bucket = current_minute_bucket() - 1
    _add(tenant, "svc-multi", "op-multi", bucket, total=500, errors=5)  # instance A
    await sketch_aggregator._flush_once()
    _add(tenant, "svc-multi", "op-multi", bucket, total=500, errors=45)  # instance B
    await sketch_aggregator._flush_once()

    fields = await redis_client.client.hgetall(_counter_key(SketchKey(tenant, "svc-multi", "op-multi", bucket)))
    assert (int(fields["total"]), int(fields["errors"])) == (1000, 50)
    await sketch_aggregator._aggregate_once()
    assert await _error_rate("svc-multi", "op-multi") == pytest.approx(0.05)


async def test_tenants_never_mix(_redis_clean):
    bucket = current_minute_bucket() - 1
    _add("tenant-a", "shared-svc", "shared-op", bucket, total=100, errors=10)
    _add("tenant-b", "shared-svc", "shared-op", bucket, total=100, errors=0)
    await sketch_aggregator._flush_once()
    await sketch_aggregator._aggregate_once()

    set_tenant_id("tenant-a")
    assert await _error_rate("shared-svc", "shared-op") == pytest.approx(0.10)
    set_tenant_id("tenant-b")
    assert await _error_rate("shared-svc", "shared-op") == pytest.approx(0.0)


async def test_no_spans_in_the_window_writes_no_rate_and_a_zero_count(_redis_clean):
    tenant = get_tenant_id()
    _add(tenant, "svc-old", "op-old", current_minute_bucket() - 30, total=10, errors=10)
    await sketch_aggregator._aggregate_once()
    assert await _error_rate("svc-old", "op-old") is None
    assert (await storage.get_metrics("svc-old", "op-old"))["computed_span_count"] == 0


async def test_local_only_when_redis_is_down(monkeypatch):
    tenant = get_tenant_id()
    monkeypatch.setattr(type(redis_client), "configured", property(lambda self: False))
    _add(tenant, "svc-local", "op-local", current_minute_bucket() - 1, total=50, errors=5)
    await sketch_aggregator._flush_once()  # keeps recent minutes locally
    await sketch_aggregator._aggregate_once()
    assert await _error_rate("svc-local", "op-local") == pytest.approx(0.10)


# --- ingest feeds the counters -----------------------------------------------


def _otlp_span(op: str, error: bool) -> dict:
    return {
        "service_name": "svc-ingest",
        "operation_name": op,
        "span_kind": "SERVER",
        "duration_ms": 10.0,
        "attributes": {"http.response.status_code": 503 if error else 200},
        "recorded_at": datetime.now(timezone.utc).isoformat(),
    }


async def test_ingest_counts_plain_otel_errors():
    tenant = get_tenant_id()
    await telemetry_ingestion.ingest_spans([_otlp_span("GET /a", i < 3) for i in range(30)])
    assert _local(tenant, "svc-ingest", "GET /a", 0) == (30, 3)


async def test_flag_off_counts_nothing(monkeypatch):
    monkeypatch.setattr(settings, "slo_streaming_error_rate_enabled", False)
    await telemetry_ingestion.ingest_spans([_otlp_span("GET /b", True) for _ in range(5)])
    assert error_counter_store.active_keys() == set()


async def test_backfill_spans_are_not_counted():
    old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    await telemetry_ingestion.ingest_spans([{**_otlp_span("GET /c", True), "recorded_at": old}])
    assert error_counter_store.active_keys() == set()


async def test_flag_off_aggregate_writes_no_error_rate(monkeypatch, _redis_clean):
    tenant = get_tenant_id()
    _add(tenant, "svc-off", "op-off", current_minute_bucket() - 1, total=10, errors=1)
    monkeypatch.setattr(settings, "slo_streaming_error_rate_enabled", False)
    await sketch_aggregator._aggregate_once()
    assert await _error_rate("svc-off", "op-off") is None


# --- flushes in flight --------------------------------------------------------


async def test_a_pass_during_a_counter_flush_counts_the_minute_once(_redis_clean, monkeypatch):
    """A pass that starts while counts are on their way to Redis waits, then finds them there."""
    tenant = get_tenant_id()
    _add(tenant, "svc-fl", "op-fl", current_minute_bucket() - 1, total=40, errors=4)
    aggregator = SketchAggregator()  # its own lock: the task below waits on it
    passes = []
    real_pipeline = redis_client.client.pipeline

    def pipeline_with_a_pass_started_before_it(*args, **kwargs):
        pipe = real_pipeline(*args, **kwargs)
        real_execute = pipe.execute

        async def execute(*a, **kw):
            if not passes:  # the flush's write, not one of the pass's own reads
                passes.append(asyncio.create_task(aggregator._aggregate_once()))
                await asyncio.wait(passes, timeout=0.3)  # as far as it gets before the write
            return await real_execute(*a, **kw)

        pipe.execute = execute
        return pipe

    monkeypatch.setattr(redis_client.client, "pipeline", pipeline_with_a_pass_started_before_it)
    await aggregator._flush_once()
    await asyncio.gather(*passes)

    assert len(passes) == 1
    metrics = await storage.get_metrics("svc-fl", "op-fl")
    assert metrics["computed_span_count"] == 40
    assert metrics["computed_error_rate"] == pytest.approx(0.10)
    assert error_counter_store.active_keys() == set()


async def test_failed_counter_flush_keeps_the_counts(_redis_clean, monkeypatch):
    tenant = get_tenant_id()
    now = current_minute_bucket()
    _add(tenant, "svc-ff", "op-ff", now - 1, total=10, errors=1)
    real_pipeline = redis_client.client.pipeline

    def failing_pipeline(*args, **kwargs):
        pipe = real_pipeline(*args, **kwargs)

        async def execute(*a, **kw):
            raise ConnectionError("redis went away")

        pipe.execute = execute
        return pipe

    monkeypatch.setattr(redis_client.client, "pipeline", failing_pipeline)
    await sketch_aggregator._flush_once()
    assert _local(tenant, "svc-ff", "op-ff", now - 5) == (10, 1)

    monkeypatch.undo()
    await sketch_aggregator._flush_once()
    fields = await redis_client.client.hgetall(_counter_key(SketchKey(tenant, "svc-ff", "op-ff", now - 1)))
    assert (int(fields["total"]), int(fields["errors"])) == (10, 1)


# --- sampling weights and throughput -------------------------------


def test_sampled_spans_count_by_their_weight():
    now = current_minute_bucket()
    error_counter_store.add("t", "svc", "op", now, False, 4.0)
    error_counter_store.add("t", "svc", "op", now, True, 4.0)
    error_counter_store.add("t", "svc", "op", now, False)
    assert _local("t", "svc", "op", now) == (9.0, 4.0)


async def test_throughput_sums_every_instance_and_weights(_redis_clean):
    """Two ingest processes share the traffic; the worker's throughput counts both, weighted."""
    tenant = get_tenant_id()
    bucket = current_minute_bucket() - 1
    for _ in range(300):  # instance A: unsampled
        error_counter_store.add(tenant, "svc-tp", "op-tp", bucket, False)
    await sketch_aggregator._flush_once()
    for _ in range(150):  # instance B: kept 1 in 2
        error_counter_store.add(tenant, "svc-tp", "op-tp", bucket, False, 2.0)
    await sketch_aggregator._flush_once()

    window_before = _window_minutes()
    await sketch_aggregator._aggregate_once()
    window_after = _window_minutes()
    metrics = await storage.get_metrics("svc-tp", "op-tp")
    assert metrics["computed_span_count"] == 600
    # Either side of the aggregation: a new minute starting between them shortens the window by a whole minute.
    assert metrics["computed_throughput_rpm"] in (pytest.approx(600 / window_before, rel=0.05), pytest.approx(600 / window_after, rel=0.05))


def _window_minutes() -> float:
    from agenttel_server.platform.telemetry.sketch_aggregator import AGGREGATE_WINDOW_BUCKETS

    now = datetime.now(timezone.utc)
    start = (current_minute_bucket() - AGGREGATE_WINDOW_BUCKETS) * 60
    return max((now.timestamp() - start) / 60.0, 1.0)


async def test_ingest_counts_each_span_with_its_weight():
    now_iso = datetime.now(timezone.utc).isoformat()
    tenant = get_tenant_id()
    await telemetry_ingestion.ingest_spans([{
        "service_name": "svc-w", "operation_name": "op-w", "duration_ms": 5, "end_time": now_iso,
        "attributes": {"SampleRate": 10},
    }])
    assert _local(tenant, "svc-w", "op-w", current_minute_bucket() - 1) == (10.0, 0.0)
