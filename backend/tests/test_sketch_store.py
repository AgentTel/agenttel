"""Unit tests for SketchStore (issue #58 streaming p99 — Phase 1)."""

from __future__ import annotations

import asyncio
import random

import pytest
from ddsketch import DDSketch
from ddsketch.pb.ddsketch_pb2 import DDSketch as DDSketchPb
from ddsketch.pb.proto import DDSketchProto

from agenttel_server.models.events import EventType
from agenttel_server.platform.telemetry import sketches as sketches_mod
from agenttel_server.platform.telemetry.sketches import (
    PER_TENANT_SKETCH_CAP,
    SketchStore,
    bucket_for_iso,
    current_minute_bucket,
    is_stale,
)


def test_sketch_p99_accuracy_within_1pct() -> None:
    """Feeding a uniform sample produces a p99 within DDSketch's 1% guarantee."""
    rng = random.Random(42)
    samples = [rng.uniform(0, 1000) for _ in range(10_000)]
    true_p99 = sorted(samples)[int(len(samples) * 0.99) - 1]

    sketch = DDSketch(relative_accuracy=0.01)
    for s in samples:
        sketch.add(s)
    approx = sketch.get_quantile_value(0.99)

    rel_err = abs(approx - true_p99) / true_p99
    assert rel_err < 0.01, f"Expected <1% error, got {rel_err:.4%}"


@pytest.mark.asyncio
async def test_cardinality_cap_enforced_and_warning_emitted() -> None:
    """10,001 unique keys: only the first 10,000 are accepted; one warning fires."""
    from agenttel_server.agents import coordinator as coord_mod
    from agenttel_server.core import audit as audit_mod

    store = SketchStore()
    published: list = []

    async def fake_publish(event):
        published.append(event)
        return 0

    async def fake_log_action(**kwargs):
        return None

    original_publish = coord_mod.coordinator.publish_event
    original_log = audit_mod.audit_logger.log_action
    coord_mod.coordinator.publish_event = fake_publish
    audit_mod.audit_logger.log_action = fake_log_action
    try:
        accepted = 0
        for i in range(PER_TENANT_SKETCH_CAP + 1):
            ok = store.add("tenant-a", "svc", f"op-{i}", bucket=1000, value=10.0)
            if ok:
                accepted += 1
        # Let scheduled tasks run.
        for _ in range(5):
            await asyncio.sleep(0)
    finally:
        coord_mod.coordinator.publish_event = original_publish
        audit_mod.audit_logger.log_action = original_log

    assert accepted == PER_TENANT_SKETCH_CAP
    assert store.tenant_sketch_count("tenant-a") == PER_TENANT_SKETCH_CAP
    assert len(published) == 1
    assert published[0].event_type == EventType.CARDINALITY_WARNING


@pytest.mark.asyncio
async def test_warning_dedup_within_5min_window() -> None:
    """Second cap-exceeded inside the 5-min window emits no new warning."""
    from agenttel_server.agents import coordinator as coord_mod
    from agenttel_server.core import audit as audit_mod

    store = SketchStore()
    published: list = []

    async def fake_publish(event):
        published.append(event)
        return 0

    async def fake_log_action(**kwargs):
        return None

    # Pre-fill to cap so the next adds always trigger _maybe_warn.
    for i in range(PER_TENANT_SKETCH_CAP):
        store.add("tenant-a", "svc", f"op-{i}", bucket=1, value=1.0)

    original_publish = coord_mod.coordinator.publish_event
    original_log = audit_mod.audit_logger.log_action
    coord_mod.coordinator.publish_event = fake_publish
    audit_mod.audit_logger.log_action = fake_log_action
    try:
        store.add("tenant-a", "svc", "overflow-1", bucket=1, value=1.0)
        for _ in range(3):
            await asyncio.sleep(0)
        assert len(published) == 1

        # Second overflow within 5 min: deduped.
        store.add("tenant-a", "svc", "overflow-2", bucket=1, value=1.0)
        for _ in range(3):
            await asyncio.sleep(0)
        assert len(published) == 1

        # Advance monotonic clock past the dedup window.
        original_monotonic = sketches_mod.time.monotonic
        try:
            sketches_mod.time.monotonic = lambda: original_monotonic() + 1_000_000
            store.add("tenant-a", "svc", "overflow-3", bucket=1, value=1.0)
            for _ in range(3):
                await asyncio.sleep(0)
            assert len(published) == 2
        finally:
            sketches_mod.time.monotonic = original_monotonic
    finally:
        coord_mod.coordinator.publish_event = original_publish
        audit_mod.audit_logger.log_action = original_log


def test_serialization_round_trip_preserves_p99() -> None:
    """Three-step round-trip (sketch → bytes → sketch) keeps p99 stable."""
    s = DDSketch(relative_accuracy=0.01)
    for v in [100, 200, 300, 400, 500, 4000, 4000, 4000]:
        s.add(v)
    original_p99 = s.get_quantile_value(0.99)

    proto_bytes = DDSketchProto.to_proto(s).SerializeToString()
    pb = DDSketchPb()
    pb.ParseFromString(proto_bytes)
    restored = DDSketchProto.from_proto(pb)
    restored_p99 = restored.get_quantile_value(0.99)

    rel_err = abs(restored_p99 - original_p99) / original_p99
    assert rel_err < 1e-4


def test_add_increments_existing_bucket() -> None:
    """Repeated adds to the same key reuse the same DDSketch instance."""
    store = SketchStore()
    for v in [100, 200, 300, 4000, 4000, 4000]:
        store.add("t", "svc", "op", bucket=42, value=float(v))
    assert store.total_count() == 1
    assert store.tenant_sketch_count("t") == 1
    sketch = store._sketches[next(iter(store._sketches))]
    p99 = sketch.get_quantile_value(0.99)
    assert p99 >= 3000


def test_closed_buckets_filters_strictly_less() -> None:
    """closed_buckets returns only keys with bucket < current_minute."""
    store = SketchStore()
    store.add("t", "svc", "op", bucket=10, value=1.0)
    store.add("t", "svc", "op", bucket=11, value=1.0)
    store.add("t", "svc", "op", bucket=12, value=1.0)
    closed = store.closed_buckets(current_minute=12)
    assert {k.bucket for k in closed} == {10, 11}


def test_pop_decrements_tenant_count() -> None:
    store = SketchStore()
    store.add("t", "svc", "op-1", bucket=1, value=1.0)
    store.add("t", "svc", "op-2", bucket=1, value=1.0)
    assert store.tenant_sketch_count("t") == 2

    keys = list(store._sketches.keys())
    store.pop(keys[0])
    assert store.tenant_sketch_count("t") == 1

    store.pop(keys[1])
    # Last pop removes the tenant entry entirely.
    assert store.tenant_sketch_count("t") == 0
    assert "t" not in store._tenant_counts


def test_bucket_for_iso_and_is_stale() -> None:
    assert bucket_for_iso("not-a-timestamp") is None
    # 2026-05-12 00:00 UTC → epoch 1778544000s → minute bucket 29642400
    assert bucket_for_iso("2026-05-12T00:00:00+00:00") == 29642400
    assert is_stale(bucket=0, now_bucket=15) is True
    assert is_stale(bucket=10, now_bucket=15) is False


def test_current_minute_bucket_is_monotonic() -> None:
    a = current_minute_bucket()
    b = current_minute_bucket()
    assert b >= a


def test_cardinality_warning_event_type_value() -> None:
    """OVERRIDE #3 — exact enum value for the new event type."""
    assert EventType.CARDINALITY_WARNING.value == "telemetry.cardinality_warning"


@pytest.mark.asyncio
async def test_maybe_warn_publishes_agent_event_with_correct_payload() -> None:
    """Verify _maybe_warn schedules a publish with the right AgentEvent shape."""
    from agenttel_server.agents import coordinator as coord_mod

    store = SketchStore()
    # Pre-fill to cap
    for i in range(PER_TENANT_SKETCH_CAP):
        store.add("tenant-z", "svc", f"op-{i}", bucket=1, value=1.0)

    captured: list = []

    async def fake_publish(event):
        captured.append(event)
        return 0

    original = coord_mod.coordinator.publish_event
    coord_mod.coordinator.publish_event = fake_publish
    try:
        store.add("tenant-z", "svc", "overflow", bucket=1, value=1.0)
        # Allow the scheduled task(s) to run.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    finally:
        coord_mod.coordinator.publish_event = original

    cardinality_events = [
        e for e in captured if e.event_type == EventType.CARDINALITY_WARNING
    ]
    assert len(cardinality_events) == 1
    evt = cardinality_events[0]
    assert evt.tenant_id == "tenant-z"
    assert evt.source_agent == "platform-telemetry"
    assert evt.data["tenant_id"] == "tenant-z"
    assert evt.data["reason"] == "tenant_cap"
    assert evt.data["cap"] == PER_TENANT_SKETCH_CAP
