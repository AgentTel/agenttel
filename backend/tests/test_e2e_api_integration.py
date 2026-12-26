"""End-to-end API integration tests.

Exercise full request cycles through real endpoints, verifying response shapes,
status codes, and data round-trips against the PostgreSQL backend.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from httpx import AsyncClient
from ulid import ULID

from agenttel_server.agents.registry import agent_registry
from agenttel_server.core.audit import audit_logger
from agenttel_server.data.storage import storage
from agenttel_server.models.incident import Incident, IncidentContext, IncidentEvent, Severity
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import SloBudget, SloDefinition, SloType
from agenttel_server.models.telemetry_store import LogQuery
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.telemetry_store import telemetry_store
from agenttel_server.plugins import build_agents

pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _logs(service_name: str) -> list[dict]:
    """Stored log records for a service, newest first, as dicts (``severity`` is the text)."""
    records = await telemetry_store.search_logs(get_tenant_id(), LogQuery(service_name=service_name))
    return [{"severity": r.severity_text, **r.model_dump()} for r in records]


def _make_service(name: str, tier: str = "standard", *, team: str | None = None) -> Service:
    """Create a minimal Service model."""
    return Service(
        name=name,
        tier=tier,
        first_seen=datetime.now(timezone.utc),
        last_seen=datetime.now(timezone.utc),
        team=team,
    )


def _make_operation(service_name: str, op_name: str) -> Operation:
    """Create a minimal Operation model."""
    return Operation(
        name=op_name,
        service_name=service_name,
        latency_p50_ms=12.5,
        latency_p99_ms=95.0,
        error_rate=0.01,
        throughput_rpm=500.0,
    )


def _make_slo(
    slo_id: str,
    service_name: str,
    slo_type: SloType = SloType.AVAILABILITY,
    target: float = 0.999,
) -> SloDefinition:
    """Create a minimal SloDefinition model."""
    return SloDefinition(
        id=slo_id,
        name=f"{service_name}-{slo_type.value}",
        service_name=service_name,
        slo_type=slo_type,
        target=target,
    )


def _make_incident(
    incident_id: str,
    service_name: str,
    severity: Severity = Severity.HIGH,
    status: str = "active",
) -> Incident:
    """Create a minimal Incident model."""
    return Incident(
        id=incident_id,
        title=f"Incident on {service_name}",
        severity=severity,
        status=status,
        service_name=service_name,
        detected_at=datetime.now(timezone.utc),
        detected_by="responder-agent",
        context=IncidentContext(
            whats_happening=f"Error spike on {service_name}",
            whats_affected=service_name,
        ),
        timeline=[
            IncidentEvent(
                timestamp=datetime.now(timezone.utc),
                source="agent",
                event_type="detected",
                description="Anomaly detected",
            ),
        ],
    )


async def _create_ingest_key(client: AsyncClient) -> str:
    """Create an ingest key and return the raw key string."""
    resp = await client.post(
        "/api/data-sources/keys",
        json={"name": "e2e-test-key", "client_name": "E2ETest", "environment": "test"},
    )
    assert resp.status_code == 200
    return resp.json()["data"]["raw_key"]


# ---------------------------------------------------------------------------
# Service Lifecycle
# ---------------------------------------------------------------------------

class TestServiceLifecycle:
    """Service listing and detail endpoints."""

    async def test_list_services_empty(self, client: AsyncClient):
        """GET /api/services returns an empty list when no services exist."""
        resp = await client.get("/api/services")
        assert resp.status_code == 200

        body = resp.json()
        assert body["data"] == []
        assert body["error"] is None
        assert body["meta"]["total"] == 0
        assert body["meta"]["has_more"] is False

    async def test_list_services_with_data(self, client: AsyncClient):
        """GET /api/services returns all seeded services."""
        for name in ["payment-svc", "auth-svc", "order-svc"]:
            await storage.save_service(_make_service(name))

        resp = await client.get("/api/services")
        assert resp.status_code == 200

        body = resp.json()
        assert body["meta"]["total"] == 3
        assert len(body["data"]) == 3
        returned_names = {s["name"] for s in body["data"]}
        assert returned_names == {"payment-svc", "auth-svc", "order-svc"}

    async def test_get_service_detail(self, client: AsyncClient):
        """GET /api/services/{name} returns full detail with operations."""
        svc = _make_service("detail-svc", "critical")
        await storage.save_service(svc)
        await storage.save_operation(_make_operation("detail-svc", "POST /pay"))
        await storage.save_operation(_make_operation("detail-svc", "GET /status"))

        resp = await client.get("/api/services/detail-svc")
        assert resp.status_code == 200

        body = resp.json()
        assert body["error"] is None
        data = body["data"]
        assert data["name"] == "detail-svc"
        assert data["tier"] == "critical"
        assert len(data["operations"]) == 2
        op_names = {op["name"] for op in data["operations"]}
        assert op_names == {"POST /pay", "GET /status"}
        # Health section should exist (even if computed as defaults)
        assert "health" in data

    async def test_get_service_not_found(self, client: AsyncClient):
        """GET /api/services/nonexistent returns 404."""
        resp = await client.get("/api/services/nonexistent")
        assert resp.status_code == 404

    async def test_pagination_params(self, client: AsyncClient):
        """GET /api/services supports limit and offset pagination."""
        for i in range(5):
            await storage.save_service(_make_service(f"page-svc-{i}"))

        resp = await client.get("/api/services?limit=2&offset=0")
        assert resp.status_code == 200
        body = resp.json()
        assert len(body["data"]) == 2
        assert body["meta"]["total"] == 5
        assert body["meta"]["limit"] == 2
        assert body["meta"]["offset"] == 0
        assert body["meta"]["has_more"] is True

        # Second page
        resp2 = await client.get("/api/services?limit=2&offset=2")
        body2 = resp2.json()
        assert len(body2["data"]) == 2
        assert body2["meta"]["offset"] == 2


# ---------------------------------------------------------------------------
# SLO Lifecycle
# ---------------------------------------------------------------------------

class TestSloLifecycle:
    """SLO creation, listing, and budget endpoints."""

    async def test_create_slo_via_api(self, client: AsyncClient):
        """POST /api/slos creates a new SLO definition. The server assigns
        the id (ULID) — any client-supplied id is ignored."""
        await storage.save_service(_make_service("slo-svc"))

        payload = {
            "name": "slo-svc-availability",
            "service_name": "slo-svc",
            "slo_type": "availability",
            "target": 0.999,
            "window_days": 30,
        }
        resp = await client.post("/api/slos", json=payload)
        assert resp.status_code == 200

        body = resp.json()
        assert body["error"] is None
        # Server-assigned ULID, not whatever client sent.
        assert body["data"]["id"]
        ULID.from_str(body["data"]["id"])
        assert body["data"]["target"] == 0.999
        assert body["data"]["slo_type"] == "availability"

    async def test_list_slos_with_data(self, client: AsyncClient):
        """GET /api/slos returns all SLOs."""
        # Use unique ULID-based ids per call. The slos table has a global
        # ``id PRIMARY KEY`` and ``ON CONFLICT(id)`` does not refresh
        # tenant_id, so reusing literal ids like ``slo-0`` across tests
        # would leave the rows under a prior test's tenant and this test
        # would see len(body["data"]) == 0.
        await storage.save_service(_make_service("slo-list-svc"))

        for _ in range(3):
            slo = _make_slo(str(ULID()), "slo-list-svc")
            await storage.save_slo(slo)

        resp = await client.get("/api/slos")
        assert resp.status_code == 200

        body = resp.json()
        assert body["meta"]["total"] == 3
        assert len(body["data"]) == 3

    async def test_get_slo_budget(self, client: AsyncClient):
        """GET /api/slos/{id}/budget returns SLO with budget data."""
        slo_id = str(ULID())
        slo = _make_slo(slo_id, "budget-svc")
        await storage.save_service(_make_service("budget-svc"))
        await storage.save_slo(slo)

        budget = SloBudget(
            slo_id=slo_id,
            budget_remaining=0.85,
            burn_rate=1.2,
            budget_minutes_remaining=120.0,
        )
        await storage.save_slo_budget(budget)

        resp = await client.get(f"/api/slos/{slo_id}/budget")
        assert resp.status_code == 200

        body = resp.json()
        assert body["error"] is None
        data = body["data"]
        assert data["slo"]["id"] == slo_id
        assert data["budget"]["budget_remaining"] == 0.85
        assert data["budget"]["burn_rate"] == 1.2

    async def test_get_slo_budget_not_found(self, client: AsyncClient):
        """GET /api/slos/{id}/budget returns 404 for nonexistent SLO."""
        resp = await client.get("/api/slos/nonexistent-id/budget")
        assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Agent Endpoints
# ---------------------------------------------------------------------------

class TestAgentEndpoints:
    """Agent listing, detail, insights, and start/stop endpoints."""

    async def test_list_agents(self, client: AsyncClient):
        """GET /api/agents returns all registered agents."""
        # Ensure built-in agents are registered
        if not agent_registry.list_all():
            build_agents(agent_registry)

        resp = await client.get("/api/agents")
        assert resp.status_code == 200

        body = resp.json()
        assert body["error"] is None
        agents = body["data"]
        assert len(agents) >= 2

        agent_ids = {a["id"] for a in agents}
        expected_ids = {
            "slo-agent",
            "error-budget-agent",
        }
        assert expected_ids.issubset(agent_ids)

    async def test_get_agent_detail(self, client: AsyncClient):
        """GET /api/agents/{id} returns agent info."""
        if not agent_registry.get("slo-agent"):
            build_agents(agent_registry)

        resp = await client.get("/api/agents/slo-agent")
        assert resp.status_code == 200

        body = resp.json()
        assert body["error"] is None
        data = body["data"]
        assert data["id"] == "slo-agent"
        assert "name" in data
        assert "status" in data
        assert "config" in data

    async def test_get_agent_not_found(self, client: AsyncClient):
        """GET /api/agents/nonexistent returns 404."""
        resp = await client.get("/api/agents/nonexistent-agent-xyz")
        assert resp.status_code == 404

    async def test_get_agent_insights(self, client: AsyncClient):
        """GET /api/agents/{id}/insights returns insights data."""
        if not agent_registry.get("slo-agent"):
            build_agents(agent_registry)

        resp = await client.get("/api/agents/slo-agent/insights")
        assert resp.status_code == 200

        body = resp.json()
        assert body["error"] is None
        data = body["data"]
        # SLO agent insights have specific keys
        assert "agent" in data
        assert "summary" in data
        assert "coverage" in data
        assert "proposals" in data
        assert "budgets" in data

    async def test_start_stop_agent(self, client: AsyncClient):
        """POST start/stop toggles agent status."""
        if not agent_registry.get("slo-agent"):
            build_agents(agent_registry)

        # Start
        resp = await client.post("/api/agents/slo-agent/start")
        assert resp.status_code == 200
        body = resp.json()
        assert body["data"]["status"] == "running"

        # Started for this tenant (a saved setting, not the agent's status)
        agent = agent_registry.get("slo-agent")
        assert agent is not None
        assert agent.config.enabled is True

        # Stop
        resp = await client.post("/api/agents/slo-agent/stop")
        assert resp.status_code == 200
        body = resp.json()
        assert body["data"]["status"] == "stopped"
        assert agent.config.enabled is False

    async def test_start_agent_not_found(self, client: AsyncClient):
        """POST /api/agents/nonexistent/start returns 404."""
        resp = await client.post("/api/agents/nonexistent-id/start")
        assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Approval Workflow
# ---------------------------------------------------------------------------

class TestApprovalWorkflow:
    """Approval listing and resolution endpoints."""

    async def test_approval_lifecycle(self, client: AsyncClient):
        """Create approval, list pending, then resolve it."""
        from agenttel_server.platform.approval import approval_workflow

        # Create an approval request via internal API
        req = await approval_workflow.create_request(
            agent_id="slo-agent",
            action_id=str(ULID()),
            action_type="propose_slo",
            description="Propose 99.9% availability SLO",
            reasoning="Service needs an availability target",
            risk_level="low",
        )
        request_id = req.id

        # List pending approvals
        resp = await client.get("/api/approvals?pending_only=true")
        assert resp.status_code == 200
        body = resp.json()
        assert body["meta"]["total"] >= 1
        pending_ids = {a["id"] for a in body["data"]}
        assert request_id in pending_ids

        # Resolve — approve
        resp = await client.post(
            f"/api/approvals/{request_id}",
            json={"approved": True, "comment": "Looks good", "decided_by": "admin"},
        )
        assert resp.status_code == 200
        resolved = resp.json()["data"]
        assert resolved["status"] == "approved"
        assert resolved["resolved_by"] == "admin"

        # Verify no longer pending
        resp = await client.get("/api/approvals?pending_only=true")
        body = resp.json()
        pending_ids = {a["id"] for a in body["data"]}
        assert request_id not in pending_ids

    async def test_resolve_approval_not_found(self, client: AsyncClient):
        """POST /api/approvals/nonexistent returns 404."""
        resp = await client.post(
            "/api/approvals/nonexistent-id",
            json={"approved": True, "decided_by": "admin"},
        )
        assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Health & Operational
# ---------------------------------------------------------------------------

class TestHealthEndpoints:
    """Health check endpoints."""

    async def test_health_endpoint(self, client: AsyncClient):
        """GET /health returns minimal ok status (no internal details)."""
        resp = await client.get("/health")
        assert resp.status_code == 200

        body = resp.json()
        assert body["status"] in ("ok", "degraded")
        assert "uptime_seconds" in body
        # Internal details moved to /api/health/detail (auth required)
        assert "database" not in body
        assert "agents" not in body

    async def test_health_live(self, client: AsyncClient):
        """GET /health/live returns minimal liveness response."""
        resp = await client.get("/health/live")
        assert resp.status_code == 200

        body = resp.json()
        assert body["status"] == "ok"

    async def test_health_ready(self, client: AsyncClient):
        """GET /health/ready returns readiness with DB and Redis status."""
        resp = await client.get("/health/ready")
        assert resp.status_code == 200

        body = resp.json()
        assert body["status"] in ("ready", "not_ready")
        assert body["database"] in ("connected", "unavailable")
        assert body["redis"] in ("connected", "unavailable")


# ---------------------------------------------------------------------------
# Audit Trail
# ---------------------------------------------------------------------------

class TestAuditTrail:
    """Audit log endpoints."""

    async def test_audit_trail(self, client: AsyncClient):
        """Log actions and verify they appear in GET /api/audit."""
        await audit_logger.log_action(
            agent_id="slo-agent",
            action_type="propose_slo",
            description="Proposed 99.9% availability SLO for payment-svc",
            status="executed",
        )
        await audit_logger.log_action(
            agent_id="responder-agent",
            action_type="open_ticket",
            description="Opened a ticket for auth-svc error spike",
            status="executed",
        )

        resp = await client.get("/api/audit")
        assert resp.status_code == 200

        body = resp.json()
        assert body["meta"]["total"] >= 2
        assert len(body["data"]) >= 2

        # Verify structure of audit entries
        entry = body["data"][0]
        assert "id" in entry
        assert "agent_id" in entry
        assert "action_type" in entry
        assert "description" in entry
        assert "status" in entry
        assert "timestamp" in entry

    async def test_audit_filter_by_agent(self, client: AsyncClient):
        """GET /api/audit?agent=slo-agent returns filtered entries."""
        await audit_logger.log_action(
            agent_id="slo-agent",
            action_type="check_budgets",
            description="Checked SLO budgets",
            status="executed",
        )
        await audit_logger.log_action(
            agent_id="watcher-agent",
            action_type="check_alerts",
            description="Checked alert rules",
            status="executed",
        )

        resp = await client.get("/api/audit?agent=slo-agent")
        assert resp.status_code == 200
        body = resp.json()
        for entry in body["data"]:
            assert entry["agent_id"] == "slo-agent"


# ---------------------------------------------------------------------------
# Ingestion Endpoints
# ---------------------------------------------------------------------------

class TestIngestionEndpoints:
    """OTLP metrics and logs ingestion endpoints."""

    async def test_ingest_metrics_otlp(self, client: AsyncClient):
        """POST /v1/metrics with OTLP payload records metrics."""
        key = await _create_ingest_key(client)

        payload = {
            "resourceMetrics": [
                {
                    "resource": {
                        "attributes": [
                            {"key": "service.name", "value": {"stringValue": "e2e-metric-svc"}},
                        ],
                    },
                    "scopeMetrics": [
                        {
                            "metrics": [
                                {
                                    "name": "http.latency",
                                    "gauge": {
                                        "dataPoints": [{"asDouble": 42.5}],
                                    },
                                },
                            ],
                        },
                    ],
                },
            ],
        }

        resp = await client.post(
            "/v1/metrics",
            json=payload,
            headers={"X-AgentTel-API-Key": key},
        )
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["processed"] >= 1

    async def test_ingest_logs_otlp(self, client: AsyncClient):
        """POST /v1/logs with OTLP payload records log events."""
        key = await _create_ingest_key(client)

        payload = {
            "resourceLogs": [
                {
                    "resource": {
                        "attributes": [
                            {"key": "service.name", "value": {"stringValue": "e2e-log-svc"}},
                        ],
                    },
                    "scopeLogs": [
                        {
                            "logRecords": [
                                {
                                    "severityText": "ERROR",
                                    "body": {"stringValue": "Database connection timed out"},
                                },
                            ],
                        },
                    ],
                },
            ],
        }

        resp = await client.post(
            "/v1/logs",
            json=payload,
            headers={"X-AgentTel-API-Key": key},
        )
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["processed"] == 1

        # Verify persistence
        events = await _logs("e2e-log-svc")
        assert len(events) >= 1
        assert events[0]["severity"] == "ERROR"
        assert events[0]["body"] == "Database connection timed out"

    async def test_ingest_metrics_missing_key_auth_disabled(self, client: AsyncClient):
        """POST /v1/metrics without API key succeeds when auth is disabled (default)."""
        resp = await client.post(
            "/v1/metrics",
            json={"resourceMetrics": []},
        )
        # When auth is disabled, the header is optional — defaults to anonymous
        assert resp.status_code == 200


# ---------------------------------------------------------------------------
# Error Handling
# ---------------------------------------------------------------------------

class TestErrorHandling:
    """Error response and validation tests."""

    async def test_invalid_json_body(self, client: AsyncClient):
        """POST with invalid SLO body returns 422."""
        # Missing required fields
        resp = await client.post("/api/slos", json={"bad": "data"})
        assert resp.status_code == 422

    async def test_create_slo_invalid_type(self, client: AsyncClient):
        """POST /api/slos with invalid slo_type returns 422."""
        payload = {
            "id": str(ULID()),
            "name": "bad-slo",
            "service_name": "some-svc",
            "slo_type": "not_a_real_type",
            "target": 0.99,
        }
        resp = await client.post("/api/slos", json=payload)
        assert resp.status_code == 422
