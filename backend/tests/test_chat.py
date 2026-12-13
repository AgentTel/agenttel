"""Tests for the chat endpoint."""

from __future__ import annotations

from datetime import datetime, timezone

from httpx import AsyncClient
from ulid import ULID

from agenttel_server.api.chat import _gather_context
from agenttel_server.data.storage import storage
from agenttel_server.models.incident import Incident, Severity
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import SloBudget, SloDefinition, SloType


async def test_chat_no_data(client: AsyncClient) -> None:
    """Chat endpoint returns a response even with no seeded data."""
    resp = await client.post("/api/chat", json={"message": "How is payment-service doing?"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["error"] is None
    assert "reply" in body["data"]
    assert isinstance(body["data"]["sources"], list)


async def test_chat_with_seeded_service(client: AsyncClient) -> None:
    """Chat returns service data when it exists."""
    # Seed a service using the storage API
    await storage.save_service(Service(name="payment-service", tier="critical"))
    await storage.save_operation(Operation(
        name="POST /api/payments",
        service_name="payment-service",
        latency_p50_ms=45.0,
        latency_p99_ms=180.0,
        error_rate=0.002,
        throughput_rpm=120.0,
    ))

    resp = await client.post("/api/chat", json={"message": "What is the health of my services?"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["error"] is None
    assert "payment-service" in body["data"]["reply"].lower() or "services" in body["data"]["sources"]


async def test_chat_incident_routing(client: AsyncClient) -> None:
    """Chat routes to incident data when keywords are present, and names who detected it."""
    await storage.save_incident(Incident(
        id=str(ULID()), title="Checkout down", severity=Severity.HIGH, service_name="checkout",
        detected_at=datetime.now(timezone.utc), detected_by="my-agent",
    ))

    resp = await client.post("/api/chat", json={"message": "Are there any active incidents?"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["data"]["agent_id"] == "my-agent"
    assert "incidents" in body["data"]["sources"]


async def test_chat_slo_routing(client: AsyncClient) -> None:
    """Chat routes to SLO data when keywords are present."""
    resp = await client.post("/api/chat", json={"message": "How are SLO budgets looking?"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["data"]["agent_id"] == "slo-agent"


async def test_the_slo_context_gives_budget_as_a_percent():
    """budget_remaining is a fraction: 0.958 is 95.8 % left, not "1.0%"."""
    slo = SloDefinition(id=str(ULID()), name="Pay", service_name="checkout", slo_type=SloType.AVAILABILITY, target=0.999)
    await storage.save_slo(slo)
    await storage.save_slo_budget(SloBudget(slo_id=slo.id, budget_remaining=0.958, burn_rate=0.5))

    context, _, _ = await _gather_context("how is the slo budget?")

    assert {"name": "Pay", "statement": "99.9% availability", "budget_remaining": "95.8%", "burn": "0.50×"} in context["slos"]
