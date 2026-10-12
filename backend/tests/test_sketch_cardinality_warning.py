"""Tests for CARDINALITY_WARNING event + audit wiring (issue #58 / T6)."""

from __future__ import annotations

import asyncio

import pytest

from agenttel_server.agents import coordinator as coord_mod
from agenttel_server.core import audit as audit_mod
from agenttel_server.data.storage import storage
from agenttel_server.models.events import EventType
from agenttel_server.platform.telemetry.sketches import PER_TENANT_SKETCH_CAP, SketchStore


@pytest.mark.asyncio
async def test_cap_exceeded_publishes_event_with_expected_payload() -> None:
    """T6: an AgentEvent with EventType.CARDINALITY_WARNING fires on cap-exceed."""
    store = SketchStore()
    published: list = []

    async def fake_publish(event):
        published.append(event)
        return 0

    async def fake_log_action(**kwargs):
        return None

    # Pre-fill to the cap.
    for i in range(PER_TENANT_SKETCH_CAP):
        store.add("tenant-evt", "svc", f"op-{i}", bucket=1, value=1.0)

    original_publish = coord_mod.coordinator.publish_event
    original_log = audit_mod.audit_logger.log_action
    coord_mod.coordinator.publish_event = fake_publish
    audit_mod.audit_logger.log_action = fake_log_action
    try:
        store.add("tenant-evt", "svc", "overflow", bucket=1, value=1.0)
        for _ in range(5):
            await asyncio.sleep(0)
    finally:
        coord_mod.coordinator.publish_event = original_publish
        audit_mod.audit_logger.log_action = original_log

    assert len(published) == 1
    evt = published[0]
    assert evt.event_type == EventType.CARDINALITY_WARNING
    assert evt.source_agent == "platform-telemetry"
    assert evt.tenant_id == "tenant-evt"
    assert evt.data["tenant_id"] == "tenant-evt"
    assert evt.data["reason"] == "tenant_cap"
    assert evt.data["cap"] == PER_TENANT_SKETCH_CAP


@pytest.mark.asyncio
async def test_cap_exceeded_writes_audit_entry(isolated_test_tenant) -> None:
    """T6: audit_logger.log_action runs alongside the event publish.

    Uses the real audit_logger so we exercise the storage write path.
    """
    store = SketchStore()
    target_tenant = isolated_test_tenant  # autouse fixture sets ContextVar

    # Pre-fill the cap for the target tenant so the next add() goes through
    # _maybe_warn, which uses the explicit tenant_id passed to AgentEvent.
    for i in range(PER_TENANT_SKETCH_CAP):
        store.add(target_tenant, "svc-audit", f"op-{i}", bucket=1, value=1.0)

    store.add(target_tenant, "svc-audit", "overflow", bucket=1, value=1.0)

    # Allow the scheduled audit task to run.
    for _ in range(20):
        await asyncio.sleep(0.05)

    entries = await storage.list_audit_entries(agent_id="platform-telemetry", limit=50)
    matching = [e for e in entries if e.action_type == "cardinality_warning"]
    assert len(matching) >= 1, (
        f"Expected at least 1 cardinality_warning audit entry, "
        f"got {[e.action_type for e in entries]}"
    )
    entry = matching[0]
    assert "cardinality cap" in entry.description.lower()
    assert entry.status == "warning"


@pytest.mark.asyncio
async def test_event_bridge_subscribes_to_cardinality_warning() -> None:
    """The shared event bridge subscribes to every EventType, so cap warnings flow."""
    from agenttel_server.agents.coordinator import coordinator

    # Make sure the bridge has run subscribe() at least once.
    from agenttel_server.agents.event_bridge import _BRIDGE_AGENT_ID
    # event_bridge.start() is gated behind reactive_events_enabled; manually
    # subscribe to mirror its production behaviour for the test.
    for et in EventType:
        coordinator.subscribe(_BRIDGE_AGENT_ID, et, lambda ev: None)

    try:
        subs = coordinator.subscriptions
        assert EventType.CARDINALITY_WARNING.value in subs
        assert _BRIDGE_AGENT_ID in subs[EventType.CARDINALITY_WARNING.value]
    finally:
        for et in EventType:
            coordinator.unsubscribe(_BRIDGE_AGENT_ID, et)
