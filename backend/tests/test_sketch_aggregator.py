"""Tests for the streaming p99 aggregator."""

from __future__ import annotations

import asyncio
import contextlib

import pytest
from ddsketch import DDSketch

from agenttel_server.data.storage import storage
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.redis_client import redis_client
from agenttel_server.platform.telemetry.error_counters import error_counter_store
from agenttel_server.platform.telemetry.sketch_aggregator import (
    SketchAggregator,
    _deserialize_sketch,
    _redis_key,
    _serialize_sketch,
    sketch_aggregator,
)
from agenttel_server.platform.telemetry.sketches import (
    SketchKey,
    current_minute_bucket,
    sketch_store,
)


@pytest.fixture(autouse=True)
def _clean_sketches():
    error_counter_store.clear()
    sketch_store._sketches.clear()
    sketch_store._tenant_counts.clear()
    sketch_store._last_warning_at.clear()
    yield
    sketch_store._sketches.clear()
    sketch_store._tenant_counts.clear()
    sketch_store._last_warning_at.clear()


@pytest.fixture
async def _redis_clean():
    """Ensure Redis is initialized and free of leftover sketch and counter keys.

    Resets ``redis_client._client`` on teardown when this fixture is the one
    that initialized it, so subsequent tests that rely on
    ``redis_client.configured == False`` aren't poisoned by session-wide
    state leakage.
    """
    from agenttel_server.config import settings

    initialized_here = False
    if not redis_client.configured:
        await redis_client.initialize(settings.redis_url)
        initialized_here = True
    try:
        for pattern in ("sketch*", "errcount*"):
            async for k in redis_client.client.scan_iter(match=pattern, count=200):
                await redis_client.client.delete(k)
    except Exception:
        pass
    yield
    if initialized_here:
        with contextlib.suppress(Exception):
            await redis_client.close()
        redis_client._client = None


async def _merged(tenant_id: str, svc: str, op: str) -> DDSketch | None:
    """The sketch a pass would read one operation's percentiles from."""
    return (await sketch_aggregator._read_window()).operations[(tenant_id, svc, op)].sketch


def test_imports_clean() -> None:
    """The round-trip helpers exist with the expected names."""
    assert callable(_serialize_sketch)
    assert callable(_deserialize_sketch)
    assert sketch_aggregator is not None


def test_serialize_deserialize_round_trip_preserves_p99() -> None:
    s = DDSketch(relative_accuracy=0.01)
    for v in [100, 200, 300, 4000, 4000, 4000]:
        s.add(v)
    payload = _serialize_sketch(s)
    assert isinstance(payload, str)
    restored = _deserialize_sketch(payload)
    assert restored is not None
    assert abs(restored.get_quantile_value(0.99) - s.get_quantile_value(0.99)) < 1.0


def test_deserialize_returns_none_for_garbage() -> None:
    assert _deserialize_sketch(None) is None
    assert _deserialize_sketch("not-base64") is None
    assert _deserialize_sketch(b"definitely-not-proto") is None


def test_redis_key_format_includes_instance_id() -> None:
    """Per-instance keys avoid cross-instance write races (Section 2.3 step 7)."""
    key = SketchKey("t-1", "svc-x", "op-y", bucket=42)
    rk = _redis_key(key)
    # sketch2:{tenant}:{svc}:{op}:{bucket}:{instance_id}
    assert rk.startswith("sketch2:t-1:svc-x:op-y:42:")
    # Has instance suffix and 6 colon-separated parts.
    assert len(rk.split(":")) == 6


@pytest.mark.asyncio
async def test_flush_writes_closed_buckets_to_redis(_redis_clean) -> None:
    """_flush_once moves closed-bucket sketches from memory to Redis with TTL."""
    tenant_id = get_tenant_id()
    now_bucket = current_minute_bucket()
    closed_bucket = now_bucket - 1

    sketch_store.add(tenant_id, "svc", "op", closed_bucket, 1000.0)
    sketch_store.add(tenant_id, "svc", "op", closed_bucket, 2000.0)
    sketch_store.add(tenant_id, "svc", "op", closed_bucket, 4000.0)

    assert sketch_store.total_count() == 1

    await sketch_aggregator._flush_once()

    # Sketch popped from local store.
    assert sketch_store.total_count() == 0

    # Key present in Redis with TTL ≤ 900s.
    keys = []
    async for k in redis_client.client.scan_iter(match="sketch*", count=100):
        keys.append(k)
    assert len(keys) == 1
    key = keys[0] if isinstance(keys[0], str) else keys[0].decode()
    ttl = await redis_client.client.ttl(key)
    assert 0 < ttl <= 900


@pytest.mark.asyncio
async def test_aggregate_writes_p99_to_metrics(_redis_clean) -> None:
    """_aggregate_once reads sketches from Redis + local and writes computed_latency_*."""
    tenant_id = get_tenant_id()
    now_bucket = current_minute_bucket()
    closed_bucket = now_bucket - 1

    # Inject closed-bucket data, flush to Redis.
    for _ in range(100):
        sketch_store.add(tenant_id, "svc-a", "op-a", closed_bucket, 4000.0)
    await sketch_aggregator._flush_once()

    # Now run the aggregator.
    await sketch_aggregator._aggregate_once()

    metrics = await storage.get_metrics("svc-a", "op-a")
    assert metrics is not None, "metrics row missing after aggregate"
    p99 = metrics.get("computed_latency_p99_ms", 0)
    assert 3950 <= p99 <= 4050, f"Expected p99 ≈ 4000, got {p99}"
    assert metrics.get("computed_latency_p50_ms", 0) > 0
    assert metrics.get("computed_latency_p95_ms", 0) > 0


@pytest.mark.asyncio
async def test_aggregate_falls_back_to_local_when_redis_unavailable(monkeypatch) -> None:
    """When Redis is unavailable, the aggregator still emits p99 from local sketches."""
    tenant_id = get_tenant_id()
    now_bucket = current_minute_bucket()

    for _ in range(100):
        sketch_store.add(tenant_id, "svc-b", "op-b", now_bucket, 2500.0)

    # Simulate Redis unavailable by patching the redis_client.configured property.
    monkeypatch.setattr(
        type(redis_client), "configured", property(lambda self: False),
    )

    await sketch_aggregator._aggregate_once()

    metrics = await storage.get_metrics("svc-b", "op-b")
    assert metrics is not None
    p99 = metrics.get("computed_latency_p99_ms", 0)
    assert 2475 <= p99 <= 2525, f"Expected p99 ≈ 2500 from local-only, got {p99}"


@pytest.mark.asyncio
async def test_flush_drops_stale_local_when_redis_down() -> None:
    """When Redis is unavailable, closed buckets older than 15 min are dropped."""
    tenant_id = get_tenant_id()
    now_bucket = current_minute_bucket()

    sketch_store.add(tenant_id, "svc-c", "op-c", now_bucket - 1, 1.0)
    sketch_store.add(tenant_id, "svc-c", "op-c", now_bucket - 20, 1.0)
    assert sketch_store.total_count() == 2

    # Force "Redis unavailable" path.
    original = type(redis_client).configured
    type(redis_client).configured = property(lambda self: False)
    try:
        await sketch_aggregator._flush_once()
    finally:
        type(redis_client).configured = original

    # The 20-min-old bucket is dropped; the 1-min-old bucket is kept for local merge.
    assert sketch_store.total_count() == 1


@pytest.mark.asyncio
async def test_aggregate_writes_zero_when_no_data_in_window(_redis_clean) -> None:
    """When (tenant, svc, op) has no recent data, aggregator writes 0 to signal absence."""
    tenant_id = get_tenant_id()
    now_bucket = current_minute_bucket()

    # Inject a key with a bucket far outside the 5-bucket window.
    old_bucket = now_bucket - 100
    sketch = DDSketch(relative_accuracy=0.01)
    sketch.add(9999.0)
    payload = _serialize_sketch(sketch)
    key = SketchKey(tenant_id, "svc-z", "op-z", old_bucket)
    await redis_client.client.set(_redis_key(key), payload, ex=900)

    await sketch_aggregator._aggregate_once()

    metrics = await storage.get_metrics("svc-z", "op-z")
    assert metrics is not None
    assert metrics.get("computed_latency_p99_ms", -1) == 0.0


def test_aggregator_singleton_is_a_sketch_aggregator() -> None:
    assert isinstance(sketch_aggregator, SketchAggregator)


@pytest.mark.asyncio
async def test_aggregate_loop_main_import_path() -> None:
    """main.py import path stays clean — covers the lifespan wiring."""
    # Sanity: the module is importable and the feature flag exists.
    from agenttel_server.config import settings
    from agenttel_server.main import app  # noqa: F401
    assert hasattr(settings, "slo_streaming_p99_enabled")


# --- the just-closed minute, flushes in flight, late spans ---------------------


@pytest.mark.asyncio
async def test_merge_sees_the_just_closed_minute_before_its_flush(_redis_clean) -> None:
    """A minute that closed but isn't flushed yet still counts.

    The merge used to read Redis plus only the current minute, so right after
    a rollover a pass found nothing and wrote p99 = 0.
    """
    tenant_id = get_tenant_id()
    closed_bucket = current_minute_bucket() - 1
    for _ in range(50):
        sketch_store.add(tenant_id, "svc-r", "op-r", closed_bucket, 3000.0)

    merged = await _merged(tenant_id, "svc-r", "op-r")

    assert merged is not None
    assert 2970 <= merged.get_quantile_value(0.99) <= 3030


@pytest.mark.asyncio
async def test_aggregate_across_a_minute_rollover_writes_the_real_p99(_redis_clean, monkeypatch) -> None:
    """Spans land in minute M; the pass runs in M+1 before any flush.

    This is the order that made test_sustained_latency_injection_fires_critical_alert flaky.
    """
    from agenttel_server.platform.telemetry import sketch_aggregator as aggregator_module

    tenant_id = get_tenant_id()
    minute = current_minute_bucket()
    for _ in range(100):
        sketch_store.add(tenant_id, "svc-roll", "op-roll", minute, 4000.0)
    monkeypatch.setattr(aggregator_module, "current_minute_bucket", lambda: minute + 1)

    await sketch_aggregator._aggregate_once()

    metrics = await storage.get_metrics("svc-roll", "op-roll")
    assert metrics is not None
    assert 3950 <= metrics.get("computed_latency_p99_ms", 0) <= 4050


def _fifty_spans(tenant_id: str, svc: str, op: str) -> None:
    """In the minute that just closed, not flushed yet."""
    closed_bucket = current_minute_bucket() - 1  # read once, so all fifty are in one minute
    for _ in range(50):
        sketch_store.add(tenant_id, svc, op, closed_bucket, 2000.0)
        error_counter_store.add(tenant_id, svc, op, closed_bucket, False)


@pytest.mark.asyncio
async def test_a_pass_during_a_flush_counts_the_minute_once(_redis_clean, monkeypatch) -> None:
    """A pass that starts while a minute is on its way to Redis finds it there or here, never both or neither."""
    _fifty_spans(get_tenant_id(), "svc-f", "op-f")
    aggregator = SketchAggregator()  # its own lock: the tasks below wait on it
    passes = []
    real_set = redis_client.client.set

    async def set_with_a_pass_started_before_it(*args, **kwargs):
        passes.append(asyncio.create_task(aggregator._aggregate_once()))
        await asyncio.wait(passes, timeout=0.3)  # as far as it gets before the write
        return await real_set(*args, **kwargs)

    monkeypatch.setattr(redis_client.client, "set", set_with_a_pass_started_before_it)
    await aggregator._flush_once()
    await asyncio.gather(*passes)

    assert len(passes) == 1
    metrics = await storage.get_metrics("svc-f", "op-f")
    assert metrics["computed_span_count"] == 50
    assert 1980 <= metrics["computed_latency_p99_ms"] <= 2020
    assert sketch_store.total_count() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("at_scan", [1, 2, 3])
async def test_a_flush_during_a_pass_counts_the_minute_once(_redis_clean, monkeypatch, at_scan: int) -> None:
    """A flush due at any point of a pass's reads: a pass that read a minute here and, once the flush had
    moved it, in Redis as well would count its spans twice."""
    _fifty_spans(get_tenant_id(), "svc-g", "op-g")
    aggregator = SketchAggregator()
    flushes, scans = [], []
    real_scan = redis_client.client.scan_iter

    async def scan_with_a_flush_started_before_it(*args, **kwargs):
        scans.append(args)
        if len(scans) == at_scan:
            flushes.append(asyncio.create_task(aggregator._flush_once()))
            await asyncio.wait(flushes, timeout=0.3)  # as far as it gets before the read
        async for key in real_scan(*args, **kwargs):
            yield key

    monkeypatch.setattr(redis_client.client, "scan_iter", scan_with_a_flush_started_before_it)
    await aggregator._aggregate_once()
    await asyncio.gather(*flushes)

    metrics = await storage.get_metrics("svc-g", "op-g")
    assert metrics["computed_span_count"] == 50
    assert 1980 <= metrics["computed_latency_p99_ms"] <= 2020


@pytest.mark.asyncio
async def test_failed_flush_keeps_the_minute_for_the_next_flush(_redis_clean, monkeypatch) -> None:
    """A Redis error during the write must not lose the minute."""
    tenant_id = get_tenant_id()
    closed_bucket = current_minute_bucket() - 1
    sketch_store.add(tenant_id, "svc-x", "op-x", closed_bucket, 1500.0)

    async def failing_set(*args, **kwargs):
        raise ConnectionError("redis went away")

    monkeypatch.setattr(redis_client.client, "set", failing_set)
    await sketch_aggregator._flush_once()

    assert sketch_store.total_count() == 1
    merged = await _merged(tenant_id, "svc-x", "op-x")
    assert merged is not None and merged.count == 1

    monkeypatch.undo()
    await sketch_aggregator._flush_once()
    assert sketch_store.total_count() == 0


@pytest.mark.asyncio
async def test_late_spans_add_to_a_minute_already_flushed(_redis_clean) -> None:
    """A second flush of the same minute merges in Redis instead of overwriting."""
    tenant_id = get_tenant_id()
    closed_bucket = current_minute_bucket() - 1
    key = SketchKey(tenant_id, "svc-l", "op-l", closed_bucket)
    sketch_store.add(tenant_id, "svc-l", "op-l", closed_bucket, 100.0)
    await sketch_aggregator._flush_once()
    sketch_store.add(tenant_id, "svc-l", "op-l", closed_bucket, 200.0)  # a late span
    await sketch_aggregator._flush_once()

    stored = _deserialize_sketch(await redis_client.client.get(_redis_key(key)))
    assert stored is not None and stored.count == 2
