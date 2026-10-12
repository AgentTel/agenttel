"""Comprehensive tests for pagination, filtering, and sorting across all list endpoints."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient
from ulid import ULID

from agenttel_server.data.storage import storage
from agenttel_server.models.approval import ApprovalRequest, ApprovalStatus
from agenttel_server.models.incident import Incident, Severity
from agenttel_server.models.notification import NotificationChannel, NotificationRecord
from agenttel_server.models.service import Service
from agenttel_server.models.slo import SloDefinition, SloProposal, SloType

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _seed_services(count: int, tier: str = "standard") -> list[Service]:
    """Create and persist *count* services."""
    services = []
    for i in range(count):
        svc = Service(
            name=f"svc-{tier}-{i:03d}",
            tier=tier,
            first_seen=datetime.now(timezone.utc),
            last_seen=datetime.now(timezone.utc),
        )
        await storage.save_service(svc)
        services.append(svc)
    return services


async def _seed_incidents(count: int, severity: str = "high", status: str = "active",
                          service_name: str = "svc-a") -> list[Incident]:
    """Create and persist *count* incidents."""
    incidents = []
    base = datetime(2025, 1, 1)
    for i in range(count):
        inc = Incident(
            id=str(ULID()),
            title=f"Incident {i}",
            severity=Severity(severity),
            status=status,
            service_name=service_name,
            detected_at=base + timedelta(minutes=i),
        )
        await storage.save_incident(inc)
        incidents.append(inc)
    return incidents


async def _seed_slos(count: int, service_name: str = "svc-a",
                     slo_type: SloType = SloType.AVAILABILITY) -> list[SloDefinition]:
    """Create and persist *count* SLOs."""
    slos = []
    base = datetime(2025, 1, 1)
    for i in range(count):
        slo = SloDefinition(
            id=str(ULID()),
            name=f"SLO {i}",
            service_name=service_name,
            slo_type=slo_type,
            target=0.999,
            created_at=base + timedelta(minutes=i),
        )
        await storage.save_slo(slo)
        slos.append(slo)
    return slos


async def _seed_approvals(count: int, status: str = "pending",
                          risk_level: str = "medium") -> list[ApprovalRequest]:
    """Create and persist *count* approval requests."""
    approvals = []
    base = datetime(2025, 1, 1)
    for i in range(count):
        req = ApprovalRequest(
            id=str(ULID()),
            agent_id="agent-1",
            action_id=str(ULID()),
            action_type="scale_up",
            description=f"Approval {i}",
            reasoning="test",
            risk_level=risk_level,
            status=ApprovalStatus(status),
            created_at=base + timedelta(minutes=i),
        )
        await storage.save_approval(req)
        approvals.append(req)
    return approvals


async def _seed_proposals(count: int, status: str = "pending") -> list[SloProposal]:
    """Create and persist *count* SLO proposals."""
    proposals = []
    base = datetime(2025, 1, 1)
    for i in range(count):
        p = SloProposal(
            id=str(ULID()),
            agent_id="slo-agent",
            service_name="svc-a",
            operation_name="GET /health",
            slo_type=SloType.LATENCY,
            proposed_target=0.995,
            reasoning="test",
            observed_baseline=0.99,
            headroom_pct=10.0,
            created_at=base + timedelta(minutes=i),
            status=status,
        )
        await storage.save_slo_proposal(p)
        proposals.append(p)
    return proposals


async def _seed_notifications(count: int, channel_type: str = "in_app",
                              status: str = "sent") -> list[NotificationRecord]:
    """Create and persist *count* notification records."""
    records = []
    base = datetime(2025, 1, 1)
    for i in range(count):
        rec = NotificationRecord(
            id=str(ULID()),
            channel_type=channel_type,
            recipient=f"user-{i}",
            subject=f"Subject {i}",
            body=f"Body {i}",
            status=status,
            created_at=(base + timedelta(minutes=i)).isoformat(),
        )
        await storage.save_notification(rec)
        records.append(rec)
    return records


async def _seed_channels(count: int, channel_type: str = "slack",
                         enabled: bool = True) -> list[NotificationChannel]:
    """Create and persist *count* notification channels."""
    channels = []
    base = datetime(2025, 1, 1)
    for i in range(count):
        ch = NotificationChannel(
            id=str(ULID()),
            channel_type=channel_type,
            enabled=enabled,
            config={"name": f"channel-{i}"},
            created_at=(base + timedelta(minutes=i)).isoformat(),
        )
        await storage.save_channel(ch)
        channels.append(ch)
    return channels


# ---------------------------------------------------------------------------
# Services endpoint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_services_default_pagination(client: AsyncClient):
    """Default pagination returns meta with total, limit=50, offset=0."""
    await _seed_services(3)
    resp = await client.get("/api/services")
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["data"]) == 3
    assert body["meta"]["total"] == 3
    assert body["meta"]["limit"] == 50
    assert body["meta"]["offset"] == 0
    assert body["meta"]["has_more"] is False
    assert body["error"] is None


@pytest.mark.asyncio
async def test_services_custom_limit_offset(client: AsyncClient):
    """Custom limit and offset work correctly."""
    await _seed_services(10)
    resp = await client.get("/api/services?limit=3&offset=2")
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["data"]) == 3
    assert body["meta"]["total"] == 10
    assert body["meta"]["offset"] == 2
    assert body["meta"]["has_more"] is True


@pytest.mark.asyncio
async def test_services_has_more_false_at_end(client: AsyncClient):
    """has_more is False when offset + limit >= total."""
    await _seed_services(5)
    resp = await client.get("/api/services?limit=3&offset=3")
    body = resp.json()
    assert body["meta"]["has_more"] is False


@pytest.mark.asyncio
async def test_services_out_of_range_offset(client: AsyncClient):
    """Offset beyond total returns empty data with correct total."""
    await _seed_services(3)
    resp = await client.get("/api/services?limit=10&offset=100")
    assert resp.status_code == 200
    body = resp.json()
    assert body["data"] == []
    assert body["meta"]["total"] == 3
    assert body["meta"]["has_more"] is False


@pytest.mark.asyncio
async def test_services_filter_by_tier(client: AsyncClient):
    """Tier filter returns only matching services."""
    await _seed_services(3, tier="critical")
    await _seed_services(2, tier="standard")
    resp = await client.get("/api/services?tier=critical")
    body = resp.json()
    assert body["meta"]["total"] == 3
    assert all(s["tier"] == "critical" for s in body["data"])


@pytest.mark.asyncio
async def test_services_search_by_name(client: AsyncClient):
    """Search filter matches service names containing the query string."""
    await _seed_services(3, tier="critical")
    await _seed_services(2, tier="standard")
    # All critical services have "critical" in their name
    resp = await client.get("/api/services?search=critical")
    body = resp.json()
    assert body["meta"]["total"] == 3


@pytest.mark.asyncio
async def test_services_sort_by_name_asc(client: AsyncClient):
    """Sorting by name ascending returns alphabetical order."""
    await _seed_services(5)
    resp = await client.get("/api/services?sort_by=name&sort_order=asc")
    body = resp.json()
    names = [s["name"] for s in body["data"]]
    assert names == sorted(names)


@pytest.mark.asyncio
async def test_services_sort_by_name_desc(client: AsyncClient):
    """Sorting by name descending returns reverse alphabetical order."""
    await _seed_services(5)
    resp = await client.get("/api/services?sort_by=name&sort_order=desc")
    body = resp.json()
    names = [s["name"] for s in body["data"]]
    assert names == sorted(names, reverse=True)


@pytest.mark.asyncio
async def test_services_combined_filter_and_pagination(client: AsyncClient):
    """Filters and pagination work together."""
    await _seed_services(10, tier="critical")
    await _seed_services(5, tier="standard")
    resp = await client.get("/api/services?tier=critical&limit=3&offset=0")
    body = resp.json()
    assert len(body["data"]) == 3
    assert body["meta"]["total"] == 10
    assert body["meta"]["has_more"] is True


# ---------------------------------------------------------------------------
# Incidents endpoint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_incidents_default_pagination(client: AsyncClient):
    """Default pagination returns meta."""
    await _seed_incidents(5)
    resp = await client.get("/api/incidents")
    body = resp.json()
    assert body["meta"]["total"] == 5
    assert body["meta"]["limit"] == 50
    assert body["meta"]["has_more"] is False


@pytest.mark.asyncio
async def test_incidents_filter_by_status(client: AsyncClient):
    """Status filter returns only matching incidents."""
    await _seed_incidents(3, status="active")
    await _seed_incidents(2, status="resolved")
    resp = await client.get("/api/incidents?status=active")
    body = resp.json()
    assert body["meta"]["total"] == 3
    assert all(i["status"] == "active" for i in body["data"])


@pytest.mark.asyncio
async def test_incidents_filter_by_severity(client: AsyncClient):
    """Severity filter returns only matching incidents."""
    await _seed_incidents(3, severity="critical")
    await _seed_incidents(2, severity="low")
    resp = await client.get("/api/incidents?severity=critical")
    body = resp.json()
    assert body["meta"]["total"] == 3
    assert all(i["severity"] == "critical" for i in body["data"])


@pytest.mark.asyncio
async def test_incidents_filter_by_service_name(client: AsyncClient):
    """service_name filter returns only matching incidents."""
    await _seed_incidents(4, service_name="payment-svc")
    await _seed_incidents(2, service_name="order-svc")
    resp = await client.get("/api/incidents?service_name=payment-svc")
    body = resp.json()
    assert body["meta"]["total"] == 4


@pytest.mark.asyncio
async def test_incidents_pagination(client: AsyncClient):
    """Limit and offset work on incidents."""
    await _seed_incidents(10)
    resp = await client.get("/api/incidents?limit=4&offset=2")
    body = resp.json()
    assert len(body["data"]) == 4
    assert body["meta"]["total"] == 10
    assert body["meta"]["has_more"] is True


@pytest.mark.asyncio
async def test_incidents_sort_by_detected_at_asc(client: AsyncClient):
    """Sort incidents ascending by detected_at."""
    await _seed_incidents(5)
    resp = await client.get("/api/incidents?sort_by=detected_at&sort_order=asc")
    body = resp.json()
    dates = [i["detected_at"] for i in body["data"]]
    assert dates == sorted(dates)


# ---------------------------------------------------------------------------
# SLOs endpoint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_slos_default_pagination(client: AsyncClient):
    """Default pagination on SLOs."""
    await _seed_slos(3)
    resp = await client.get("/api/slos")
    body = resp.json()
    assert body["meta"]["total"] == 3
    assert body["meta"]["has_more"] is False


@pytest.mark.asyncio
async def test_slos_filter_by_service_name(client: AsyncClient):
    """service_name filter on SLOs."""
    await _seed_slos(3, service_name="svc-a")
    await _seed_slos(2, service_name="svc-b")
    resp = await client.get("/api/slos?service_name=svc-a")
    body = resp.json()
    assert body["meta"]["total"] == 3


@pytest.mark.asyncio
async def test_slos_filter_by_type(client: AsyncClient):
    """slo_type filter on SLOs."""
    await _seed_slos(3, slo_type=SloType.AVAILABILITY)
    await _seed_slos(2, slo_type=SloType.LATENCY)
    resp = await client.get("/api/slos?slo_type=latency")
    body = resp.json()
    assert body["meta"]["total"] == 2


@pytest.mark.asyncio
async def test_slos_pagination_limit(client: AsyncClient):
    """Limit on SLOs."""
    await _seed_slos(8)
    resp = await client.get("/api/slos?limit=3")
    body = resp.json()
    assert len(body["data"]) == 3
    assert body["meta"]["total"] == 8
    assert body["meta"]["has_more"] is True


# ---------------------------------------------------------------------------
# SLO Proposals endpoint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_proposals_default_pagination(client: AsyncClient):
    """Default pagination on proposals."""
    await _seed_proposals(4)
    resp = await client.get("/api/slos/proposals")
    body = resp.json()
    assert body["meta"]["total"] == 4


@pytest.mark.asyncio
async def test_proposals_filter_by_status(client: AsyncClient):
    """Status filter on proposals."""
    await _seed_proposals(3, status="pending")
    await _seed_proposals(2, status="approved")
    resp = await client.get("/api/slos/proposals?status=approved")
    body = resp.json()
    assert body["meta"]["total"] == 2


# ---------------------------------------------------------------------------
# Approvals endpoint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_approvals_default_pending_only(client: AsyncClient):
    """Default request returns only pending approvals (backward compat)."""
    await _seed_approvals(3, status="pending")
    await _seed_approvals(2, status="approved")
    resp = await client.get("/api/approvals")
    body = resp.json()
    assert body["meta"]["total"] == 3
    assert all(a["status"] == "pending" for a in body["data"])


@pytest.mark.asyncio
async def test_approvals_all_with_pending_only_false(client: AsyncClient):
    """pending_only=false returns all approvals."""
    await _seed_approvals(3, status="pending")
    await _seed_approvals(2, status="approved")
    resp = await client.get("/api/approvals?pending_only=false")
    body = resp.json()
    assert body["meta"]["total"] == 5


@pytest.mark.asyncio
async def test_approvals_filter_by_risk_level(client: AsyncClient):
    """risk_level filter on approvals."""
    await _seed_approvals(3, risk_level="high")
    await _seed_approvals(2, risk_level="low")
    # pending_only=false to see all
    resp = await client.get("/api/approvals?pending_only=false&risk_level=high")
    body = resp.json()
    assert body["meta"]["total"] == 3


@pytest.mark.asyncio
async def test_approvals_pagination(client: AsyncClient):
    """Limit and offset on approvals."""
    await _seed_approvals(10)
    resp = await client.get("/api/approvals?limit=4&offset=2")
    body = resp.json()
    assert len(body["data"]) == 4
    assert body["meta"]["total"] == 10


# ---------------------------------------------------------------------------
# Notifications endpoint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_notifications_default_pagination(client: AsyncClient):
    """Default pagination on notifications."""
    await _seed_notifications(5)
    resp = await client.get("/api/notifications")
    body = resp.json()
    assert body["meta"]["total"] == 5
    assert body["meta"]["has_more"] is False


@pytest.mark.asyncio
async def test_notifications_filter_by_channel_type(client: AsyncClient):
    """channel_type filter on notifications."""
    await _seed_notifications(3, channel_type="slack")
    await _seed_notifications(2, channel_type="email")
    resp = await client.get("/api/notifications?channel_type=slack")
    body = resp.json()
    assert body["meta"]["total"] == 3


@pytest.mark.asyncio
async def test_notifications_filter_by_status(client: AsyncClient):
    """status filter on notifications."""
    await _seed_notifications(3, status="sent")
    await _seed_notifications(2, status="failed")
    resp = await client.get("/api/notifications?status=failed")
    body = resp.json()
    assert body["meta"]["total"] == 2


@pytest.mark.asyncio
async def test_notifications_pagination(client: AsyncClient):
    """Limit and offset on notifications."""
    await _seed_notifications(8)
    resp = await client.get("/api/notifications?limit=3&offset=2")
    body = resp.json()
    assert len(body["data"]) == 3
    assert body["meta"]["total"] == 8


# ---------------------------------------------------------------------------
# Notification channels endpoint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_channels_default_pagination(client: AsyncClient):
    """Default pagination on channels."""
    await _seed_channels(4)
    resp = await client.get("/api/notifications/channels")
    body = resp.json()
    assert body["meta"]["total"] == 4
    assert body["meta"]["has_more"] is False


@pytest.mark.asyncio
async def test_channels_filter_by_type(client: AsyncClient):
    """channel_type filter on channels."""
    await _seed_channels(3, channel_type="slack")
    await _seed_channels(2, channel_type="email")
    resp = await client.get("/api/notifications/channels?channel_type=slack")
    body = resp.json()
    assert body["meta"]["total"] == 3


@pytest.mark.asyncio
async def test_channels_filter_by_enabled(client: AsyncClient):
    """enabled filter on channels."""
    await _seed_channels(3, enabled=True)
    await _seed_channels(2, enabled=False)
    resp = await client.get("/api/notifications/channels?enabled=false")
    body = resp.json()
    assert body["meta"]["total"] == 2


# ---------------------------------------------------------------------------
# Audit endpoint (already had limit/offset — now also returns full meta)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_audit_pagination_meta(client: AsyncClient):
    """Audit endpoint now returns full meta with has_more."""
    from agenttel_server.core.audit import audit_logger

    for i in range(5):
        await audit_logger.log_action(
            agent_id="agent-1",
            action_type="test",
            description=f"action {i}",
        )
    resp = await client.get("/api/audit?limit=3&offset=0")
    body = resp.json()
    assert body["meta"]["total"] == 5
    assert body["meta"]["limit"] == 3
    assert body["meta"]["offset"] == 0
    assert body["meta"]["has_more"] is True
    assert len(body["data"]) == 3


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_empty_list_returns_zero_total(client: AsyncClient):
    """An empty table returns total=0 and empty data."""
    resp = await client.get("/api/services")
    body = resp.json()
    assert body["data"] == []
    assert body["meta"]["total"] == 0
    assert body["meta"]["has_more"] is False


@pytest.mark.asyncio
async def test_invalid_sort_order_rejected(client: AsyncClient):
    """sort_order must be 'asc' or 'desc'."""
    resp = await client.get("/api/services?sort_order=invalid")
    assert resp.status_code == 422  # FastAPI validation error


@pytest.mark.asyncio
async def test_unknown_sort_field_uses_default(client: AsyncClient):
    """An unknown sort_by field gracefully falls back to the default sort."""
    await _seed_services(3)
    resp = await client.get("/api/services?sort_by=nonexistent_column")
    assert resp.status_code == 200
    body = resp.json()
    assert body["meta"]["total"] == 3
