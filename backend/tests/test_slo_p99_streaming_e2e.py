"""End-to-end regression for the SLO p99 streaming pipeline (issue #58).

Simulates the bug scenario: 4-second sustained latency with an SDK that
keeps reporting a stale 50ms baseline. Verifies the new streaming pipeline
surfaces the real p99, and the SLO Agent fires a critical burn_rate_alert.
"""

from __future__ import annotations

import contextlib
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.data.storage import storage
from agenttel_server.models.slo import SloDefinition, SloType
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.redis_client import redis_client
from agenttel_server.platform.telemetry.ingestion import telemetry_ingestion
from agenttel_server.platform.telemetry.sketch_aggregator import sketch_aggregator
from agenttel_server.platform.telemetry.sketches import sketch_store


@pytest.fixture(autouse=True)
def _clean_sketches():
    sketch_store._sketches.clear()
    sketch_store._tenant_counts.clear()
    sketch_store._last_warning_at.clear()
    yield
    sketch_store._sketches.clear()
    sketch_store._tenant_counts.clear()
    sketch_store._last_warning_at.clear()


@pytest.fixture
async def _redis_ready():
    from agenttel_server.config import settings

    initialized_here = False
    if not redis_client.available:
        await redis_client.initialize(settings.redis_url)
        initialized_here = True
    try:
        async for k in redis_client.client.scan_iter(match="sketch:*", count=200):
            await redis_client.client.delete(k)
    except Exception:
        pass
    yield
    if initialized_here:
        with contextlib.suppress(Exception):
            await redis_client.close()
        redis_client._client = None


def _build_slo(tenant_id: str, slo_id: str) -> SloDefinition:
    return SloDefinition(
        id=slo_id,
        name="Inventory latency SLO",
        service_name="inventory-service",
        operation_name="GET /api/inventory",
        slo_type=SloType.LATENCY,
        target=55.0,
        window_days=30,
        created_at=datetime.now(timezone.utc) - timedelta(days=2),
    )


def _spike_span(duration_ms: float, recorded_at: str) -> dict:
    """Mimic the #58 bug: SDK keeps reporting a stale 50ms baseline while
    real spans are at duration_ms.
    """
    return {
        "service_name": "inventory-service",
        "operation_name": "GET /api/inventory",
        "duration_ms": duration_ms,
        "status_code": 200,
        "recorded_at": recorded_at,
        "attributes": {
            "agenttel.baseline.latency_p99_ms": 50.0,
        },
    }


@pytest.mark.asyncio
async def test_sustained_latency_injection_fires_critical_alert(_redis_ready) -> None:
    """Issue #58 regression: 4s sustained latency → critical burn_rate_alert."""
    tenant_id = get_tenant_id()
    slo = _build_slo(tenant_id, "test-slo-p99-e2e")
    await storage.save_slo(slo)

    # Seed burn_history to satisfy the multi-window AND-check. T5's backfill
    # also handles this in production, but we seed directly so the test
    # doesn't depend on backfill running.
    agent = SloAgent()
    now = datetime.now(timezone.utc)
    history = [
        {
            "burn_rate": 20.0,
            "budget_remaining": 0.5,
            "timestamp": (now - timedelta(minutes=60 - i)).isoformat(),
        }
        for i in range(60)
    ]
    await agent.memory.set(f"burn_history_{slo.id}", history)
    await agent.memory.set(f"burn_history_backfilled_{slo.id}", True)

    # Inject the latency spike — 100 spans @ 4000ms with stale SDK baseline.
    spans = [_spike_span(4000.0, now.isoformat()) for _ in range(100)]
    await telemetry_ingestion.ingest_spans(spans)

    # In production, flush moves the closed bucket to Redis and aggregate
    # produces the metric. Locally the current bucket is still open, so the
    # aggregator's local-bucket merge path covers it directly.
    await sketch_aggregator._aggregate_once()

    metrics = await storage.get_metrics("inventory-service", "GET /api/inventory")
    assert metrics is not None
    p99 = metrics.get("computed_latency_p99_ms", 0)
    assert 3900 <= p99 <= 4100, f"Expected computed p99 ≈ 4000, got {p99}"
    # SDK p99 stays stale — proves the bug condition is intact.
    assert metrics.get("latency_p99_ms", 0) == 50.0

    observations = await agent.observe()
    analysis = await agent.reason(observations)
    actions = await agent.decide(analysis)

    critical_alerts = [
        a for a in actions
        if a.action_type == "burn_rate_alert"
        and a.params.get("severity") == "critical"
    ]
    assert len(critical_alerts) >= 1, (
        f"Expected critical burn_rate_alert; got "
        f"{[(a.action_type, a.params.get('severity')) for a in actions]}"
    )
    # Burn rate is computed_p99 / target = 4000/55 ≈ 72.7
    assert critical_alerts[0].params["burn_rate"] > 14.4


@pytest.mark.asyncio
async def test_without_streaming_p99_alert_does_not_fire(monkeypatch) -> None:
    """Negative: disabling the streaming flag reproduces the original #58 bug.

    With slo_streaming_p99_enabled=False the ingest path skips the sketch,
    no computed_latency_p99_ms is written, compute_budget falls back to
    the stale SDK 50ms baseline, and the multi-window AND-check sees
    burn_rate ≈ 0.91 — well below the 14.4x critical threshold.
    """
    from agenttel_server.config import settings

    monkeypatch.setattr(settings, "slo_streaming_p99_enabled", False)

    tenant_id = get_tenant_id()
    slo = _build_slo(tenant_id, "test-slo-p99-e2e-disabled")
    await storage.save_slo(slo)

    agent = SloAgent()
    # Backfill burn_history so the AND-check isn't blocked by empty history;
    # we want the test to prove the SDK-stale path produces low burn_rate.
    now = datetime.now(timezone.utc)
    history = [
        {
            "burn_rate": 0.5,
            "budget_remaining": 1.0,
            "timestamp": (now - timedelta(minutes=60 - i)).isoformat(),
        }
        for i in range(60)
    ]
    await agent.memory.set(f"burn_history_{slo.id}", history)
    await agent.memory.set(f"burn_history_backfilled_{slo.id}", True)

    spans = [_spike_span(4000.0, now.isoformat()) for _ in range(100)]
    await telemetry_ingestion.ingest_spans(spans)
    # Aggregator must NOT find any sketches because the flag is off.
    assert sketch_store.total_count() == 0

    metrics = await storage.get_metrics("inventory-service", "GET /api/inventory")
    assert metrics is not None
    # No computed metric written.
    assert metrics.get("computed_latency_p99_ms", 0) == 0
    # SDK p99 is still the stale baseline.
    assert metrics.get("latency_p99_ms", 0) == 50.0

    observations = await agent.observe()
    analysis = await agent.reason(observations)
    actions = await agent.decide(analysis)

    critical_alerts = [
        a for a in actions
        if a.action_type == "burn_rate_alert"
        and a.params.get("severity") == "critical"
    ]
    assert len(critical_alerts) == 0, (
        "With streaming disabled, the SDK-stale path must not trigger a "
        f"critical alert. Got: {critical_alerts}"
    )
