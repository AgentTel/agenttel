"""End-to-end regression for issue #58: real latency must reach the SLO agent.

Simulates the bug scenario: 4-second sustained latency with an SDK that
keeps reporting a stale 50ms baseline. The streaming pipeline surfaces the
real p99 in the operation metrics, and the SLO agent, which reads p99 from
the telemetry store's histograms (runtime PR b2), fires a critical
burn_rate_alert from the ingested spans alone: no seeded history.
"""

from __future__ import annotations

import contextlib
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.data.storage import storage
from agenttel_server.models.service import Service
from agenttel_server.models.slo import SloDefinition, SloType
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.redis_client import redis_client
from agenttel_server.platform.telemetry.derive import derive_pass
from agenttel_server.platform.telemetry.ingestion import telemetry_ingestion
from agenttel_server.platform.telemetry.sketch_aggregator import sketch_aggregator
from agenttel_server.platform.telemetry.sketches import sketch_store
from agenttel_server.platform.telemetry_store import telemetry_store
from tests.sli_traffic import write_history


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


async def _service_past_warming_up() -> None:
    """A row fires once its long window is held, and ingest would date a new service to these
    spans, so it has days of history. Warming up itself wouldn't stop these alerts."""
    await storage.save_service(Service(name="inventory-service", first_seen=datetime.now(timezone.utc) - timedelta(days=3)))
    await write_history(telemetry_store, "inventory-service", "GET /api/inventory")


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
    await _service_past_warming_up()

    agent = SloAgent()
    now = datetime.now(timezone.utc)

    # Inject the latency spike — 100 spans @ 4000ms with stale SDK baseline.
    spans = [_spike_span(4000.0, now.isoformat()) for _ in range(100)]
    await telemetry_ingestion.ingest_spans(spans)
    # The worker's derive pass writes the SDK baselines to the snapshot.
    await derive_pass.derive_tenant(get_tenant_id())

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
async def test_budget_reads_real_latency_even_without_streaming_p99(monkeypatch) -> None:
    """With the streaming flag off the operation metrics only have the SDK's
    stale 50ms, but budgets come from the spans themselves: the alert fires."""
    from agenttel_server.config import settings

    monkeypatch.setattr(settings, "slo_streaming_p99_enabled", False)
    slo = _build_slo(get_tenant_id(), "test-slo-p99-e2e-disabled")
    await storage.save_slo(slo)
    await _service_past_warming_up()

    now = datetime.now(timezone.utc)
    await telemetry_ingestion.ingest_spans([_spike_span(4000.0, now.isoformat()) for _ in range(100)])
    assert sketch_store.total_count() == 0

    agent = SloAgent()
    actions = await agent.decide(await agent.reason(await agent.observe()))

    critical_alerts = [
        a for a in actions
        if a.action_type == "burn_rate_alert" and a.params.get("severity") == "critical"
    ]
    assert len(critical_alerts) == 1
