"""Multi-instance correctness for the SCAN+merge aggregator."""

from __future__ import annotations

import contextlib
import random

import pytest
from ddsketch import DDSketch

from agenttel_server.data.storage import storage
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.redis_client import redis_client
from agenttel_server.platform.telemetry import sketch_aggregator as agg_module
from agenttel_server.platform.telemetry.error_counters import error_counter_store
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
    from agenttel_server.config import settings

    initialized_here = False
    if not redis_client.configured:
        await redis_client.initialize(settings.redis_url)
        initialized_here = True
    try:
        async for k in redis_client.client.scan_iter(match="sketch*", count=200):
            await redis_client.client.delete(k)
    except Exception:
        pass
    yield
    if initialized_here:
        with contextlib.suppress(Exception):
            await redis_client.close()
        redis_client._client = None


def _key(monkeypatch, instance: str, svc: str, op: str, bucket: int) -> str:
    """The key another instance flushes this operation's minute to."""
    with monkeypatch.context() as patch:
        patch.setattr(agg_module, "_instance_id", instance)
        return agg_module._redis_key(SketchKey(get_tenant_id(), svc, op, bucket))


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", [42, 1337, 9999, 1, 7])
async def test_two_instances_merge_within_2pct(_redis_clean, monkeypatch, seed: int) -> None:
    """Half the spans go to instance A, half to instance B → merged p99 ≈ truth."""
    tenant_id = get_tenant_id()
    bucket = current_minute_bucket() - 1  # closed bucket
    svc, op = "svc-multi", "op-multi"

    rng = random.Random(seed)
    samples = [rng.uniform(100, 5000) for _ in range(1000)]
    truth = DDSketch(relative_accuracy=0.01)
    for s in samples:
        truth.add(s)
    true_p99 = truth.get_quantile_value(0.99)

    sketch_a = DDSketch(relative_accuracy=0.01)
    sketch_b = DDSketch(relative_accuracy=0.01)
    for i, s in enumerate(samples):
        (sketch_a if i % 2 == 0 else sketch_b).add(s)

    bytes_a = agg_module._serialize_sketch(sketch_a)
    bytes_b = agg_module._serialize_sketch(sketch_b)
    await redis_client.client.set(_key(monkeypatch, "instance-A", svc, op, bucket), bytes_a, ex=900)
    await redis_client.client.set(_key(monkeypatch, "instance-B", svc, op, bucket), bytes_b, ex=900)

    aggregator = agg_module.SketchAggregator()
    merged = (await aggregator._read_window()).operations[(tenant_id, svc, op)].sketch
    assert merged is not None, "nothing merged: SCAN didn't find the keys"
    merged_p99 = merged.get_quantile_value(0.99)

    err = abs(merged_p99 - true_p99) / true_p99
    assert err < 0.02, (
        f"seed={seed}: merged p99 {merged_p99:.2f} differs from truth "
        f"{true_p99:.2f} by {err:.2%}"
    )


@pytest.mark.asyncio
async def test_aggregator_discovers_tuples_from_redis_only(_redis_clean, monkeypatch) -> None:
    """Post-restart: Redis has fresh data, local SketchStore is empty.

    The aggregator must SCAN Redis at the top of _aggregate_once to find
    (tenant, svc, op) tuples that don't appear in local active_keys().
    """
    sketch = DDSketch(relative_accuracy=0.01)
    for v in [100, 200, 300, 4000, 4000, 4000, 4000]:
        sketch.add(v)

    bucket = agg_module.current_minute_bucket()
    await redis_client.client.set(
        _key(monkeypatch, "instance-Z", "svc-restart", "op-restart", bucket),
        agg_module._serialize_sketch(sketch),
        ex=900,
    )
    assert sketch_store.total_count() == 0

    await agg_module.sketch_aggregator._aggregate_once()

    metrics = await storage.get_metrics("svc-restart", "op-restart")
    assert metrics is not None, (
        "Aggregator failed to discover (tenant, svc, op) from Redis SCAN"
    )
    p99 = metrics.get("computed_latency_p99_ms", 0)
    assert p99 > 3000, f"Expected p99 from sketch (≈4000), got {p99}"


@pytest.mark.asyncio
async def test_per_instance_keys_keep_writes_isolated(_redis_clean, monkeypatch) -> None:
    """Two different instance_ids on the same (tenant, svc, op, bucket) produce
    separate Redis keys.
    """
    bucket = current_minute_bucket() - 1

    s1 = DDSketch(relative_accuracy=0.01)
    s1.add(100.0)
    s2 = DDSketch(relative_accuracy=0.01)
    s2.add(2000.0)

    for instance, sketch in (("instance-A", s1), ("instance-B", s2)):
        key = _key(monkeypatch, instance, "svc", "op", bucket)
        await redis_client.client.set(key, agg_module._serialize_sketch(sketch), ex=900)

    keys = []
    async for k in redis_client.client.scan_iter(match="sketch*", count=100):
        key = k.decode() if isinstance(k, bytes) else k
        keys.append(key)

    assert len(keys) == 2
    assert any(k.endswith(":instance-A") for k in keys)
    assert any(k.endswith(":instance-B") for k in keys)
