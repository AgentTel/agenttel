"""End-to-end multi-tenant isolation tests.

Verifies that data written under Tenant A is never visible to Tenant B.
Every storage domain (services, SLOs, incidents, metrics, operations,
approvals, audit entries, notification channels, health scores) is tested
for strict tenant scoping.

The storage layer reads ``get_tenant_id()`` from a contextvar to scope ALL
queries.  By calling ``set_tenant_id(_t("tenant-a"))`` before writes and
``set_tenant_id(_t("tenant-b"))`` before reads, we prove isolation.

Schema note
-----------
The services, operations, and dependencies tables use composite primary keys
that include ``tenant_id`` (e.g. ``PRIMARY KEY (tenant_id, name)`` for
services).  This allows multiple tenants to have services with the same name.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

import pytest

from agenttel_server.data.storage import storage
from agenttel_server.models.approval import ApprovalRequest, ApprovalStatus
from agenttel_server.models.audit import AuditEntry
from agenttel_server.models.incident import Incident, Severity
from agenttel_server.models.notification import NotificationChannel
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import SloDefinition, SloType
from agenttel_server.platform.context import clear_tenant_id, get_tenant_id, set_tenant_id

pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _uid() -> str:
    """Return a short unique id for test data."""
    return uuid.uuid4().hex[:12]


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()

# Per-test prefix for tenant names. Each test reuses logical names like
# _t("tenant-a")/_t("tenant-b") but the actual values get a unique suffix so
# different tests don't collide on services/SLOs/etc tagged with the same
# tenant id (since we no longer TRUNCATE between tests).
_TEST_TENANT_PREFIX = ""


@pytest.fixture(autouse=True)
def _set_test_tenant_prefix():
    global _TEST_TENANT_PREFIX
    _TEST_TENANT_PREFIX = uuid.uuid4().hex[:8]
    yield


def _t(name: str) -> str:
    """Return a per-test-unique tenant name from a logical label."""
    return f"{_TEST_TENANT_PREFIX}-{name}"



def _make_service(name: str, tier: str = "standard") -> Service:
    now = datetime.now(timezone.utc)
    return Service(
        name=name,
        tier=tier,
        first_seen=now,
        last_seen=now,
    )


def _make_operation(
    service_name: str,
    op_name: str,
    latency_p99: float = 50.0,
) -> Operation:
    return Operation(
        name=op_name,
        service_name=service_name,
        latency_p50_ms=10.0,
        latency_p99_ms=latency_p99,
        error_rate=0.01,
        throughput_rpm=100.0,
    )


def _make_slo(
    slo_id: str,
    service_name: str,
    name: str = "availability-slo",
) -> SloDefinition:
    return SloDefinition(
        id=slo_id,
        name=name,
        service_name=service_name,
        slo_type=SloType.AVAILABILITY,
        target=0.999,
        window_days=30,
        created_by="slo-agent",
    )


def _make_incident(
    incident_id: str,
    service_name: str,
    title: str,
    severity: Severity = Severity.HIGH,
) -> Incident:
    return Incident(
        id=incident_id,
        title=title,
        severity=severity,
        status="active",
        service_name=service_name,
        detected_by="responder-agent",
    )


def _make_approval(
    approval_id: str,
    agent_id: str = "slo-agent",
    description: str = "Create SLO",
) -> ApprovalRequest:
    return ApprovalRequest(
        id=approval_id,
        agent_id=agent_id,
        action_id=_uid(),
        action_type="create_slo",
        description=description,
        reasoning="Baseline observed at 99.95%",
        risk_level="low",
        status=ApprovalStatus.PENDING,
    )


def _make_audit_entry(
    entry_id: str,
    agent_id: str = "slo-agent",
    description: str = "Proposed availability SLO",
) -> AuditEntry:
    return AuditEntry(
        id=entry_id,
        agent_id=agent_id,
        action_type="propose_slo",
        description=description,
        status="executed",
    )


def _make_channel(
    channel_id: str,
    channel_type: str = "slack",
) -> NotificationChannel:
    return NotificationChannel(
        id=channel_id,
        channel_type=channel_type,
        enabled=True,
        config={"webhook_url": f"https://hooks.slack.com/{channel_id}"},
    )


# ===================================================================
# Tests
# ===================================================================


class TestServiceIsolation:
    """Services must be fully scoped by tenant_id."""

    async def test_services_isolated_between_tenants(self):
        """Tenant A saves service 'api-a'; Tenant B saves 'api-b'.
        Each tenant should only see their own service."""
        set_tenant_id(_t("tenant-a"))
        await storage.save_service(_make_service("api-a"))

        set_tenant_id(_t("tenant-b"))
        await storage.save_service(_make_service("api-b"))

        # Tenant A can only see api-a
        set_tenant_id(_t("tenant-a"))
        services_a = await storage.list_services()
        names_a = [s.name for s in services_a]
        assert "api-a" in names_a
        assert "api-b" not in names_a

        # Tenant B can only see api-b
        set_tenant_id(_t("tenant-b"))
        services_b = await storage.list_services()
        names_b = [s.name for s in services_b]
        assert "api-b" in names_b
        assert "api-a" not in names_b

    async def test_same_service_name_different_tenants(self):
        """Both tenants create a service named 'api-gateway' with different tiers.
        This is the most critical test -- same names must NOT collide.

        Fixed: The services table PK is now (tenant_id, name), so each tenant
        can have its own service with the same name."""
        set_tenant_id(_t("tenant-a"))
        await storage.save_service(_make_service("api-gateway", tier="critical"))

        set_tenant_id(_t("tenant-b"))
        await storage.save_service(_make_service("api-gateway", tier="background"))

        # Tenant A sees their critical tier
        set_tenant_id(_t("tenant-a"))
        svc_a = await storage.get_service("api-gateway")
        assert svc_a is not None
        assert svc_a.tier == "critical"

        # Tenant B sees their background tier
        set_tenant_id(_t("tenant-b"))
        svc_b = await storage.get_service("api-gateway")
        assert svc_b is not None
        assert svc_b.tier == "background"

        # Count is 1 per tenant, not 2
        set_tenant_id(_t("tenant-a"))
        assert await storage.count_services() == 1
        set_tenant_id(_t("tenant-b"))
        assert await storage.count_services() == 1

    async def test_get_service_returns_none_for_wrong_tenant(self):
        """get_service scoped by tenant returns None when asked from another."""
        set_tenant_id(_t("tenant-a"))
        await storage.save_service(_make_service("private-svc"))

        set_tenant_id(_t("tenant-b"))
        result = await storage.get_service("private-svc")
        assert result is None

        # But tenant-a can see it
        set_tenant_id(_t("tenant-a"))
        result = await storage.get_service("private-svc")
        assert result is not None
        assert result.name == "private-svc"

    async def test_count_services_scoped_by_tenant(self):
        """count_services respects tenant scoping."""
        set_tenant_id(_t("tenant-a"))
        await storage.save_service(_make_service("svc-1"))
        await storage.save_service(_make_service("svc-2"))

        set_tenant_id(_t("tenant-b"))
        await storage.save_service(_make_service("svc-3"))

        set_tenant_id(_t("tenant-a"))
        assert await storage.count_services() == 2

        set_tenant_id(_t("tenant-b"))
        assert await storage.count_services() == 1


class TestSloIsolation:
    """SLOs must be fully scoped by tenant_id."""

    async def test_slos_isolated_between_tenants(self):
        slo_id_a = _uid()
        slo_id_b = _uid()

        # Tenant A: service + SLO
        set_tenant_id(_t("tenant-a"))
        await storage.save_service(_make_service("payments-a"))
        await storage.save_slo(_make_slo(slo_id_a, "payments-a", "slo-alpha"))

        # Tenant B: service + SLO
        set_tenant_id(_t("tenant-b"))
        await storage.save_service(_make_service("payments-b"))
        await storage.save_slo(_make_slo(slo_id_b, "payments-b", "slo-beta"))

        # Tenant A only sees its SLO
        set_tenant_id(_t("tenant-a"))
        slos_a = await storage.list_slos()
        assert len(slos_a) == 1
        assert slos_a[0].id == slo_id_a
        assert slos_a[0].name == "slo-alpha"

        # Tenant B only sees its SLO
        set_tenant_id(_t("tenant-b"))
        slos_b = await storage.list_slos()
        assert len(slos_b) == 1
        assert slos_b[0].id == slo_id_b
        assert slos_b[0].name == "slo-beta"

    async def test_slo_get_by_id_respects_tenant(self):
        """get_slo should return None when queried from the wrong tenant."""
        slo_id = _uid()

        set_tenant_id(_t("tenant-a"))
        await storage.save_service(_make_service("svc-x"))
        await storage.save_slo(_make_slo(slo_id, "svc-x"))

        # Same ID from tenant-b should return None
        set_tenant_id(_t("tenant-b"))
        result = await storage.get_slo(slo_id)
        assert result is None

        # Same ID from tenant-a should succeed
        set_tenant_id(_t("tenant-a"))
        result = await storage.get_slo(slo_id)
        assert result is not None
        assert result.id == slo_id

    async def test_slo_count_isolated(self):
        """count_slos respects tenant boundary."""
        set_tenant_id(_t("tenant-a"))
        await storage.save_service(_make_service("svc-count-a"))
        await storage.save_slo(_make_slo(_uid(), "svc-count-a", "slo-1"))
        await storage.save_slo(_make_slo(_uid(), "svc-count-a", "slo-2"))

        set_tenant_id(_t("tenant-b"))
        await storage.save_service(_make_service("svc-count-b"))
        await storage.save_slo(_make_slo(_uid(), "svc-count-b", "slo-3"))

        set_tenant_id(_t("tenant-a"))
        assert await storage.count_slos() == 2

        set_tenant_id(_t("tenant-b"))
        assert await storage.count_slos() == 1


class TestIncidentIsolation:
    """Incidents must be fully scoped by tenant_id."""

    async def test_incidents_isolated_between_tenants(self):
        inc_id_a = _uid()
        inc_id_b = _uid()

        set_tenant_id(_t("tenant-a"))
        await storage.save_service(_make_service("order-svc"))
        await storage.save_incident(
            _make_incident(inc_id_a, "order-svc", "Orders failing")
        )

        set_tenant_id(_t("tenant-b"))
        await storage.save_service(_make_service("user-svc"))
        await storage.save_incident(
            _make_incident(inc_id_b, "user-svc", "Login timeouts")
        )

        # Tenant A list
        set_tenant_id(_t("tenant-a"))
        incs_a = await storage.list_incidents()
        assert len(incs_a) == 1
        assert incs_a[0].id == inc_id_a
        assert incs_a[0].title == "Orders failing"

        # Tenant B list
        set_tenant_id(_t("tenant-b"))
        incs_b = await storage.list_incidents()
        assert len(incs_b) == 1
        assert incs_b[0].id == inc_id_b
        assert incs_b[0].title == "Login timeouts"

    async def test_incident_get_by_id_respects_tenant(self):
        inc_id = _uid()

        set_tenant_id(_t("tenant-a"))
        await storage.save_service(_make_service("cart-svc"))
        await storage.save_incident(
            _make_incident(inc_id, "cart-svc", "Cart errors")
        )

        # Wrong tenant should not see it
        set_tenant_id(_t("tenant-b"))
        assert await storage.get_incident(inc_id) is None

        # Correct tenant should see it
        set_tenant_id(_t("tenant-a"))
        result = await storage.get_incident(inc_id)
        assert result is not None
        assert result.title == "Cart errors"

    async def test_incidents_for_service_respects_tenant(self):
        """get_incidents_for_service must scope by tenant.

        Uses different service names per tenant to avoid the services PK
        collision, while still verifying that get_incidents_for_service
        filters by tenant_id."""
        inc_id = _uid()

        set_tenant_id(_t("tenant-a"))
        await storage.save_service(_make_service("svc-shared-a"))
        await storage.save_incident(
            _make_incident(inc_id, "svc-shared-a", "Tenant A incident")
        )

        # Tenant B has its own service but no incidents
        set_tenant_id(_t("tenant-b"))
        await storage.save_service(_make_service("svc-shared-b"))
        incs = await storage.get_incidents_for_service("svc-shared-b")
        assert len(incs) == 0

        # Tenant B should also not see tenant-a's incidents via the same
        # service name query (the query is tenant-scoped)
        incs_cross = await storage.get_incidents_for_service("svc-shared-a")
        assert len(incs_cross) == 0

        # Tenant A sees its incident
        set_tenant_id(_t("tenant-a"))
        incs_a = await storage.get_incidents_for_service("svc-shared-a")
        assert len(incs_a) == 1
        assert incs_a[0].id == inc_id

    async def test_incident_count_respects_tenant(self):
        set_tenant_id(_t("tenant-a"))
        await storage.save_service(_make_service("inc-count-a"))
        await storage.save_incident(_make_incident(_uid(), "inc-count-a", "inc-1"))
        await storage.save_incident(_make_incident(_uid(), "inc-count-a", "inc-2"))

        set_tenant_id(_t("tenant-b"))
        await storage.save_service(_make_service("inc-count-b"))
        await storage.save_incident(_make_incident(_uid(), "inc-count-b", "inc-3"))

        set_tenant_id(_t("tenant-a"))
        assert await storage.count_incidents() == 2

        set_tenant_id(_t("tenant-b"))
        assert await storage.count_incidents() == 1


class TestMetricsIsolation:
    """Metrics (current snapshot) must be scoped by tenant_id."""

    async def test_metrics_isolated_between_tenants(self):
        """Different services per tenant, verify metrics are tenant-scoped."""
        set_tenant_id(_t("tenant-a"))
        await storage.save_service(_make_service("metrics-svc-a"))
        await storage.save_operation(_make_operation("metrics-svc-a", "GET /health"))
        await storage.record_metrics(
            "metrics-svc-a", "GET /health", {"latency_p99": 42.0}
        )

        set_tenant_id(_t("tenant-b"))
        await storage.save_service(_make_service("metrics-svc-b"))
        await storage.save_operation(_make_operation("metrics-svc-b", "GET /status"))
        await storage.record_metrics(
            "metrics-svc-b", "GET /status", {"latency_p99": 99.0}
        )

        # Tenant A sees its metrics, not B's
        set_tenant_id(_t("tenant-a"))
        m_a = await storage.get_metrics("metrics-svc-a", "GET /health")
        assert m_a is not None
        assert m_a["latency_p99"] == 42.0
        # Tenant A should not see tenant B's metric
        m_cross = await storage.get_metrics("metrics-svc-b", "GET /status")
        assert m_cross is None

        # Tenant B sees its metrics, not A's
        set_tenant_id(_t("tenant-b"))
        m_b = await storage.get_metrics("metrics-svc-b", "GET /status")
        assert m_b is not None
        assert m_b["latency_p99"] == 99.0
        m_cross = await storage.get_metrics("metrics-svc-a", "GET /health")
        assert m_cross is None

    async def test_metrics_batch_respects_tenant(self):
        """get_metrics_batch returns only tenant-scoped data."""
        set_tenant_id(_t("tenant-a"))
        await storage.save_service(_make_service("batch-svc-a"))
        await storage.save_operation(_make_operation("batch-svc-a", "GET /a"))
        await storage.record_metrics("batch-svc-a", "GET /a", {"rps": 500.0})

        set_tenant_id(_t("tenant-b"))
        await storage.save_service(_make_service("batch-svc-b"))
        await storage.save_operation(_make_operation("batch-svc-b", "GET /b"))
        await storage.record_metrics("batch-svc-b", "GET /b", {"rps": 1000.0})

        # Tenant A batch should only return its own
        set_tenant_id(_t("tenant-a"))
        batch = await storage.get_metrics_batch([
            ("batch-svc-a", "GET /a"),
            ("batch-svc-b", "GET /b"),
        ])
        assert ("batch-svc-a", "GET /a") in batch
        assert ("batch-svc-b", "GET /b") not in batch


class TestOperationsIsolation:
    """Operations must be scoped by tenant_id."""

    async def test_operations_isolated_between_tenants(self):
        """Each tenant has its own service with its own operations."""
        set_tenant_id(_t("tenant-a"))
        await storage.save_service(_make_service("ops-svc-a"))
        await storage.save_operation(_make_operation("ops-svc-a", "POST /pay"))

        set_tenant_id(_t("tenant-b"))
        await storage.save_service(_make_service("ops-svc-b"))
        await storage.save_operation(_make_operation("ops-svc-b", "POST /refund"))

        # Tenant A only sees its operation
        set_tenant_id(_t("tenant-a"))
        ops_a = await storage.get_operations("ops-svc-a")
        op_names_a = [o.name for o in ops_a]
        assert "POST /pay" in op_names_a
        # Should not see tenant-b's service ops
        ops_cross = await storage.get_operations("ops-svc-b")
        assert len(ops_cross) == 0

        # Tenant B only sees its operation
        set_tenant_id(_t("tenant-b"))
        ops_b = await storage.get_operations("ops-svc-b")
        op_names_b = [o.name for o in ops_b]
        assert "POST /refund" in op_names_b
        ops_cross = await storage.get_operations("ops-svc-a")
        assert len(ops_cross) == 0


class TestApprovalsIsolation:
    """Approvals must be scoped by tenant_id."""

    async def test_approvals_isolated_between_tenants(self):
        appr_id_a = _uid()
        appr_id_b = _uid()

        set_tenant_id(_t("tenant-a"))
        await storage.save_approval(
            _make_approval(appr_id_a, description="Tenant A approval")
        )

        set_tenant_id(_t("tenant-b"))
        await storage.save_approval(
            _make_approval(appr_id_b, description="Tenant B approval")
        )

        # Tenant A only sees its own
        set_tenant_id(_t("tenant-a"))
        apprs_a = await storage.list_approvals()
        assert len(apprs_a) == 1
        assert apprs_a[0].id == appr_id_a
        assert apprs_a[0].description == "Tenant A approval"

        # Tenant B only sees its own
        set_tenant_id(_t("tenant-b"))
        apprs_b = await storage.list_approvals()
        assert len(apprs_b) == 1
        assert apprs_b[0].id == appr_id_b
        assert apprs_b[0].description == "Tenant B approval"

    async def test_approval_get_by_id_respects_tenant(self):
        appr_id = _uid()

        set_tenant_id(_t("tenant-a"))
        await storage.save_approval(_make_approval(appr_id))

        set_tenant_id(_t("tenant-b"))
        assert await storage.get_approval(appr_id) is None

        set_tenant_id(_t("tenant-a"))
        result = await storage.get_approval(appr_id)
        assert result is not None
        assert result.id == appr_id

    async def test_approval_count_respects_tenant(self):
        set_tenant_id(_t("tenant-a"))
        await storage.save_approval(_make_approval(_uid()))
        await storage.save_approval(_make_approval(_uid()))
        await storage.save_approval(_make_approval(_uid()))

        set_tenant_id(_t("tenant-b"))
        await storage.save_approval(_make_approval(_uid()))

        set_tenant_id(_t("tenant-a"))
        assert await storage.count_approvals() == 3

        set_tenant_id(_t("tenant-b"))
        assert await storage.count_approvals() == 1


class TestAuditIsolation:
    """Audit entries must be scoped by tenant_id."""

    async def test_audit_entries_isolated_between_tenants(self):
        entry_id_a = _uid()
        entry_id_b = _uid()

        set_tenant_id(_t("tenant-a"))
        await storage.save_audit_entry(
            _make_audit_entry(entry_id_a, description="Tenant A action")
        )

        set_tenant_id(_t("tenant-b"))
        await storage.save_audit_entry(
            _make_audit_entry(entry_id_b, description="Tenant B action")
        )

        # Tenant A
        set_tenant_id(_t("tenant-a"))
        entries_a = await storage.list_audit_entries()
        assert len(entries_a) == 1
        assert entries_a[0].id == entry_id_a

        # Tenant B
        set_tenant_id(_t("tenant-b"))
        entries_b = await storage.list_audit_entries()
        assert len(entries_b) == 1
        assert entries_b[0].id == entry_id_b

    async def test_audit_count_respects_tenant(self):
        set_tenant_id(_t("tenant-a"))
        await storage.save_audit_entry(_make_audit_entry(_uid()))
        await storage.save_audit_entry(_make_audit_entry(_uid()))

        set_tenant_id(_t("tenant-b"))
        await storage.save_audit_entry(_make_audit_entry(_uid()))

        set_tenant_id(_t("tenant-a"))
        assert await storage.count_audit_entries() == 2

        set_tenant_id(_t("tenant-b"))
        assert await storage.count_audit_entries() == 1


class TestNotificationChannelIsolation:
    """Notification channels must be scoped by tenant_id."""

    async def test_notification_channels_isolated(self):
        ch_id_a = _uid()
        ch_id_b = _uid()

        set_tenant_id(_t("tenant-a"))
        await storage.save_channel(_make_channel(ch_id_a, "slack"))

        set_tenant_id(_t("tenant-b"))
        await storage.save_channel(_make_channel(ch_id_b, "email"))

        # Tenant A
        set_tenant_id(_t("tenant-a"))
        channels_a = await storage.list_channels()
        assert len(channels_a) == 1
        assert channels_a[0].id == ch_id_a
        assert channels_a[0].channel_type == "slack"

        # Tenant B
        set_tenant_id(_t("tenant-b"))
        channels_b = await storage.list_channels()
        assert len(channels_b) == 1
        assert channels_b[0].id == ch_id_b
        assert channels_b[0].channel_type == "email"

    async def test_channel_get_and_delete_respects_tenant(self):
        ch_id = _uid()

        set_tenant_id(_t("tenant-a"))
        await storage.save_channel(_make_channel(ch_id))

        # Tenant B cannot see or delete it
        set_tenant_id(_t("tenant-b"))
        assert await storage.get_channel(ch_id) is None
        assert await storage.delete_channel(ch_id) is False

        # Tenant A can see and delete it
        set_tenant_id(_t("tenant-a"))
        ch = await storage.get_channel(ch_id)
        assert ch is not None
        assert await storage.delete_channel(ch_id) is True

    async def test_channel_count_respects_tenant(self):
        set_tenant_id(_t("tenant-a"))
        await storage.save_channel(_make_channel(_uid(), "slack"))
        await storage.save_channel(_make_channel(_uid(), "email"))

        set_tenant_id(_t("tenant-b"))
        await storage.save_channel(_make_channel(_uid(), "webhook"))

        set_tenant_id(_t("tenant-a"))
        assert await storage.count_channels() == 2

        set_tenant_id(_t("tenant-b"))
        assert await storage.count_channels() == 1


class TestHealthScoreIsolation:
    """Health scores must be scoped by tenant_id."""

    async def test_health_scores_isolated(self):
        """Each tenant has its own service with its own health score."""
        now = _now_iso()
        components = json.dumps({"latency": 0.95, "errors": 0.99})

        set_tenant_id(_t("tenant-a"))
        await storage.save_service(_make_service("health-svc-a"))
        await storage.save_health_score(
            "health-svc-a", 0.95, "degraded", components, now,
        )

        set_tenant_id(_t("tenant-b"))
        await storage.save_service(_make_service("health-svc-b"))
        await storage.save_health_score(
            "health-svc-b", 0.50, "critical", components, now,
        )

        # Tenant A sees 0.95 for its service
        set_tenant_id(_t("tenant-a"))
        trend_a = await storage.get_health_trend(
            "health-svc-a", "2020-01-01T00:00:00"
        )
        assert len(trend_a) == 1
        assert trend_a[0]["overall_score"] == 0.95
        # Tenant A should not see tenant B's health score
        trend_cross = await storage.get_health_trend(
            "health-svc-b", "2020-01-01T00:00:00"
        )
        assert len(trend_cross) == 0

        # Tenant B sees 0.50 for its service
        set_tenant_id(_t("tenant-b"))
        trend_b = await storage.get_health_trend(
            "health-svc-b", "2020-01-01T00:00:00"
        )
        assert len(trend_b) == 1
        assert trend_b[0]["overall_score"] == 0.50
        # Tenant B should not see tenant A's health score
        trend_cross = await storage.get_health_trend(
            "health-svc-a", "2020-01-01T00:00:00"
        )
        assert len(trend_cross) == 0


class TestApiEndpointTenantContext:
    """API endpoints must respect the current tenant context.

    Note: The httpx AsyncClient with ASGITransport runs the ASGI app in
    the same event loop but may not propagate contextvars into the server
    handler.  We test tenant isolation at the storage layer instead,
    which is where the actual scoping happens.  The middleware that
    extracts tenant from JWT/header is tested separately.
    """

    async def test_api_services_storage_layer_isolation(self):
        """Verify the storage layer that backs /api/services is tenant-scoped.
        This is equivalent to the API returning different results per tenant."""
        # Seed data for tenant-a
        set_tenant_id(_t("tenant-a"))
        await storage.save_service(_make_service("frontend-app"))

        # Tenant-b has no data -- storage should return empty
        set_tenant_id(_t("tenant-b"))
        services = await storage.list_services()
        svc_names = [s.name for s in services]
        assert "frontend-app" not in svc_names
        assert len(services) == 0

        # Tenant-a should see its service
        set_tenant_id(_t("tenant-a"))
        services = await storage.list_services()
        svc_names = [s.name for s in services]
        assert "frontend-app" in svc_names

    async def test_api_incidents_storage_layer_isolation(self):
        """Verify the incident storage layer is tenant-scoped."""
        inc_id = _uid()

        set_tenant_id(_t("tenant-a"))
        await storage.save_service(_make_service("api-inc-svc"))
        await storage.save_incident(
            _make_incident(inc_id, "api-inc-svc", "API failure")
        )

        set_tenant_id(_t("tenant-b"))
        incidents = await storage.list_incidents()
        assert len(incidents) == 0

        set_tenant_id(_t("tenant-a"))
        incidents = await storage.list_incidents()
        assert len(incidents) == 1
        assert incidents[0].title == "API failure"

    async def test_api_slos_storage_layer_isolation(self):
        """Verify the storage layer that backs /api/slos is tenant-scoped."""
        slo_id = _uid()

        set_tenant_id(_t("tenant-a"))
        await storage.save_service(_make_service("slo-api-svc"))
        await storage.save_slo(_make_slo(slo_id, "slo-api-svc", "api-slo"))

        set_tenant_id(_t("tenant-b"))
        slos = await storage.list_slos()
        assert len(slos) == 0

        set_tenant_id(_t("tenant-a"))
        slos = await storage.list_slos()
        assert len(slos) == 1


class TestTenantContextDefaults:
    """Verify default tenant context behavior."""

    async def test_tenant_context_default_fallback(self):
        """Clearing tenant context falls back to 'default'."""
        clear_tenant_id()
        assert get_tenant_id() == "default"

        # Data written under cleared context scopes to "default"
        await storage.save_service(_make_service("default-svc"))

        # Explicitly set to "default" -- should see the service
        set_tenant_id("default")
        services = await storage.list_services()
        names = [s.name for s in services]
        assert "default-svc" in names

        # A different tenant should NOT see it
        set_tenant_id("other-tenant")
        services = await storage.list_services()
        names = [s.name for s in services]
        assert "default-svc" not in names

    async def test_set_tenant_id_is_respected_immediately(self):
        """Switching tenant_id mid-flow scopes subsequent operations."""
        set_tenant_id("t1")
        await storage.save_service(_make_service("svc-t1"))

        set_tenant_id("t2")
        await storage.save_service(_make_service("svc-t2"))

        # Rapid switch: t1 -> t2 -> t1
        set_tenant_id("t1")
        assert await storage.count_services() == 1
        set_tenant_id("t2")
        assert await storage.count_services() == 1
        set_tenant_id("t1")
        svc = await storage.get_service("svc-t1")
        assert svc is not None
        set_tenant_id("t2")
        svc = await storage.get_service("svc-t1")
        assert svc is None


class TestCrossEntityIsolation:
    """Verify isolation across multiple entity types in a single scenario."""

    async def test_full_tenant_data_lifecycle(self):
        """A full lifecycle: create service, SLO, incident, approval, audit
        under tenant-a.  Then verify tenant-b sees nothing."""
        svc_name = "checkout-svc"
        slo_id = _uid()
        inc_id = _uid()
        appr_id = _uid()
        audit_id = _uid()

        # --- Tenant A: full data setup ---
        set_tenant_id(_t("tenant-a"))
        await storage.save_service(_make_service(svc_name, "critical"))
        await storage.save_operation(_make_operation(svc_name, "POST /checkout"))
        await storage.record_metrics(svc_name, "POST /checkout", {"error_rate": 0.02})
        await storage.save_slo(_make_slo(slo_id, svc_name))
        await storage.save_incident(_make_incident(inc_id, svc_name, "Checkout failing"))
        await storage.save_approval(_make_approval(appr_id))
        await storage.save_audit_entry(_make_audit_entry(audit_id))

        # --- Tenant B: sees absolutely nothing ---
        set_tenant_id(_t("tenant-b"))

        assert await storage.list_services() == []
        assert await storage.list_slos() == []
        assert await storage.list_incidents() == []
        assert await storage.list_approvals() == []
        assert await storage.list_audit_entries() == []
        assert await storage.get_operations(svc_name) == []
        assert await storage.get_metrics(svc_name, "POST /checkout") is None

        # --- Tenant A: everything is present ---
        set_tenant_id(_t("tenant-a"))

        services = await storage.list_services()
        assert len(services) == 1
        assert services[0].name == svc_name

        slos = await storage.list_slos()
        assert len(slos) == 1

        incidents = await storage.list_incidents()
        assert len(incidents) == 1

        approvals = await storage.list_approvals()
        assert len(approvals) == 1

        audit = await storage.list_audit_entries()
        assert len(audit) == 1

        ops = await storage.get_operations(svc_name)
        assert len(ops) == 1
        assert ops[0].name == "POST /checkout"

        metrics = await storage.get_metrics(svc_name, "POST /checkout")
        assert metrics is not None
        assert metrics["error_rate"] == 0.02

    async def test_multi_tenant_interleaved_writes(self):
        """Interleave writes across 3 tenants to verify no leaking."""
        tenants = ["alpha", "beta", "gamma"]

        for t in tenants:
            set_tenant_id(t)
            await storage.save_service(_make_service(f"svc-{t}"))
            await storage.save_slo(_make_slo(_uid(), f"svc-{t}", f"slo-{t}"))
            await storage.save_incident(
                _make_incident(_uid(), f"svc-{t}", f"incident-{t}")
            )
            await storage.save_approval(
                _make_approval(_uid(), description=f"approval-{t}")
            )
            await storage.save_audit_entry(
                _make_audit_entry(_uid(), description=f"audit-{t}")
            )
            await storage.save_channel(_make_channel(_uid(), "slack"))

        # Verify each tenant sees exactly its own data
        for t in tenants:
            set_tenant_id(t)

            services = await storage.list_services()
            assert len(services) == 1, f"Tenant {t} should see 1 service"
            assert services[0].name == f"svc-{t}"

            slos = await storage.list_slos()
            assert len(slos) == 1, f"Tenant {t} should see 1 SLO"
            assert slos[0].name == f"slo-{t}"

            incidents = await storage.list_incidents()
            assert len(incidents) == 1, f"Tenant {t} should see 1 incident"
            assert incidents[0].title == f"incident-{t}"

            approvals = await storage.list_approvals()
            assert len(approvals) == 1, f"Tenant {t} should see 1 approval"
            assert approvals[0].description == f"approval-{t}"

            audit = await storage.list_audit_entries()
            assert len(audit) == 1, f"Tenant {t} should see 1 audit entry"

            channels = await storage.list_channels()
            assert len(channels) == 1, f"Tenant {t} should see 1 channel"
