"""Tenant scoping, readiness and onboarding checks.

- Tenant safety (composite PKs, WebSocket scoping, ingestion auth, event scoping)
- Deploy hardening (health 503, production config hard-fail)
- Onboarding (verify-telemetry, ingestion diagnostics)
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from agenttel_server.config import Settings
from agenttel_server.data.storage import storage
from agenttel_server.models.events import AgentEvent, EventType
from agenttel_server.models.service import Service
from agenttel_server.platform.context import set_tenant_id
from agenttel_server.ws.events import EventBus

pytestmark = pytest.mark.asyncio


def _uid() -> str:
    return uuid.uuid4().hex[:12]


def _make_service(name: str, tier: str = "standard") -> Service:
    now = datetime.now(timezone.utc)
    return Service(name=name, tier=tier, first_seen=now, last_seen=now)


# ===================================================================
# Tenant Safety
# ===================================================================


class TestCompositePKIsolation:
    """Composite PKs allow same-named entities across tenants."""

    async def test_two_tenants_same_service_name(self):
        """Two tenants insert service 'payment-api' — both succeed."""
        set_tenant_id("pk-tenant-a")
        await storage.save_service(_make_service("payment-api", tier="critical"))

        set_tenant_id("pk-tenant-b")
        await storage.save_service(_make_service("payment-api", tier="background"))

        # Tenant A sees critical tier
        set_tenant_id("pk-tenant-a")
        svc_a = await storage.get_service("payment-api")
        assert svc_a is not None
        assert svc_a.tier == "critical"

        # Tenant B sees background tier
        set_tenant_id("pk-tenant-b")
        svc_b = await storage.get_service("payment-api")
        assert svc_b is not None
        assert svc_b.tier == "background"


class TestWebSocketTenantFiltering:
    """EventBus tenant-scoped WebSocket broadcasting."""

    async def test_publish_with_tenant_filters_clients(self):
        """Events only reach clients of the matching tenant."""
        bus = EventBus()
        ws_a = AsyncMock()
        ws_b = AsyncMock()
        ws_a.send_text = AsyncMock()
        ws_b.send_text = AsyncMock()

        bus.connect(ws_a, tenant_id="tenant-a")
        bus.connect(ws_b, tenant_id="tenant-b")

        await bus.publish("test_event", {"key": "value"}, tenant_id="tenant-a")

        ws_a.send_text.assert_called_once()
        ws_b.send_text.assert_not_called()

    async def test_publish_without_tenant_uses_context(self):
        """When tenant_id is not passed, auto-reads from ContextVar."""
        bus = EventBus()
        ws = AsyncMock()
        ws.send_text = AsyncMock()
        bus.connect(ws, tenant_id="ctx-tenant")

        set_tenant_id("ctx-tenant")
        await bus.publish("test_event", {"key": "value"})

        ws.send_text.assert_called_once()

    async def test_publish_to_different_tenant_not_received(self):
        """Client for tenant-a does not receive tenant-b events."""
        bus = EventBus()
        ws = AsyncMock()
        ws.send_text = AsyncMock()
        bus.connect(ws, tenant_id="tenant-a")

        set_tenant_id("tenant-b")
        await bus.publish("test_event", {"key": "value"}, tenant_id="tenant-b")

        ws.send_text.assert_not_called()

    async def test_disconnect_removes_client(self):
        """Disconnected clients are removed."""
        bus = EventBus()
        ws = AsyncMock()
        bus.connect(ws, tenant_id="t1")
        assert bus.client_count == 1

        bus.disconnect(ws)
        assert bus.client_count == 0


class TestAgentEventTenantScoping:
    """AgentEvent.tenant_id is auto-filled from ContextVar on publish."""

    async def test_event_tenant_id_auto_filled(self):
        """AgentEvent.tenant_id populated from ContextVar on publish."""
        from agenttel_server.agents.coordinator import AgentCoordinator

        coordinator = AgentCoordinator()
        received_events: list[AgentEvent] = []

        async def handler(event: AgentEvent) -> None:
            received_events.append(event)

        coordinator.subscribe("test-agent", EventType.ALERT_FIRED, handler)

        set_tenant_id("auto-fill-tenant")
        event = AgentEvent(
            event_type=EventType.ALERT_FIRED,
            source_agent="watcher-agent",
            data={"service": "test"},
        )
        assert event.tenant_id == ""  # Not set yet

        await coordinator.publish_event(event)

        assert event.tenant_id == "auto-fill-tenant"
        assert len(received_events) == 1
        assert received_events[0].tenant_id == "auto-fill-tenant"

    async def test_event_tenant_id_preserved_if_set(self):
        """If tenant_id is already set on the event, it is preserved."""
        from agenttel_server.agents.coordinator import AgentCoordinator

        coordinator = AgentCoordinator()
        set_tenant_id("context-tenant")

        event = AgentEvent(
            event_type=EventType.ALERT_FIRED,
            source_agent="watcher-agent",
            data={},
            tenant_id="explicit-tenant",
        )

        await coordinator.publish_event(event)
        assert event.tenant_id == "explicit-tenant"


class TestCoordinatorLogTenantScoping:
    """recent_events / recent_messages must not leak across tenants."""

    async def test_recent_events_filters_by_current_tenant(self):
        """Reading recent_events from tenant A's context returns only A's events."""
        from agenttel_server.agents.coordinator import AgentCoordinator

        coordinator = AgentCoordinator()

        set_tenant_id("tenant-a")
        await coordinator.publish_event(AgentEvent(
            event_type=EventType.ALERT_FIRED,
            source_agent="watcher-agent",
            data={"svc": "a-service"},
        ))

        set_tenant_id("tenant-b")
        await coordinator.publish_event(AgentEvent(
            event_type=EventType.ALERT_FIRED,
            source_agent="watcher-agent",
            data={"svc": "b-service"},
        ))

        # Tenant A reads — sees only its own event
        set_tenant_id("tenant-a")
        a_events = coordinator.recent_events()
        assert len(a_events) == 1
        assert a_events[0].data["svc"] == "a-service"
        assert a_events[0].tenant_id == "tenant-a"

        # Tenant B reads — sees only its own event
        set_tenant_id("tenant-b")
        b_events = coordinator.recent_events()
        assert len(b_events) == 1
        assert b_events[0].data["svc"] == "b-service"
        assert b_events[0].tenant_id == "tenant-b"

    async def test_recent_events_explicit_tenant_override(self):
        """Passing tenant_id explicitly overrides the ContextVar."""
        from agenttel_server.agents.coordinator import AgentCoordinator

        coordinator = AgentCoordinator()

        set_tenant_id("tenant-a")
        await coordinator.publish_event(AgentEvent(
            event_type=EventType.ALERT_FIRED,
            source_agent="watcher-agent",
            data={},
        ))

        # Read tenant A's events from tenant B's context via explicit override
        set_tenant_id("tenant-b")
        events = coordinator.recent_events(tenant_id="tenant-a")
        assert len(events) == 1
        assert events[0].tenant_id == "tenant-a"

    async def test_send_auto_fills_message_tenant_id(self):
        """AgentMessage.tenant_id is auto-filled from ContextVar on send()."""
        from agenttel_server.agents.coordinator import AgentCoordinator, AgentMessage

        coordinator = AgentCoordinator()

        async def handler(msg: AgentMessage) -> dict:
            return {"ok": True}

        coordinator.register_handler("target-agent", handler)

        set_tenant_id("send-tenant")
        msg = AgentMessage(
            from_agent="caller",
            to_agent="target-agent",
            query="ping",
        )
        assert msg.tenant_id == ""

        await coordinator.send(msg)
        assert msg.tenant_id == "send-tenant"

    async def test_recent_messages_filters_by_current_tenant(self):
        """recent_messages returns only the current tenant's messages."""
        from agenttel_server.agents.coordinator import AgentCoordinator, AgentMessage

        coordinator = AgentCoordinator()

        async def handler(msg: AgentMessage) -> dict:
            return {}

        coordinator.register_handler("target-agent", handler)

        set_tenant_id("tenant-a")
        await coordinator.send(AgentMessage(
            from_agent="caller",
            to_agent="target-agent",
            query="a-query",
        ))

        set_tenant_id("tenant-b")
        await coordinator.send(AgentMessage(
            from_agent="caller",
            to_agent="target-agent",
            query="b-query",
        ))

        set_tenant_id("tenant-a")
        a_msgs = coordinator.recent_messages()
        assert len(a_msgs) == 1
        assert a_msgs[0].query == "a-query"
        assert a_msgs[0].tenant_id == "tenant-a"

        set_tenant_id("tenant-b")
        b_msgs = coordinator.recent_messages()
        assert len(b_msgs) == 1
        assert b_msgs[0].query == "b-query"
        assert b_msgs[0].tenant_id == "tenant-b"


class TestIngestionAuth:
    """Ingestion endpoints respect auth_enabled setting."""

    async def test_ingest_spans_requires_key_when_auth_enabled(self):
        """POST /v1/traces without key → HTTP 401 (auth enabled)."""
        from agenttel_server.main import app

        with patch("agenttel_server.middleware.ingest_auth.settings") as mock_settings:
            mock_settings.auth_enabled = True
            mock_settings.jwt_secret_key = "test-secret"

            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://test",
            ) as client:
                response = await client.post(
                    "/v1/traces",
                    json={"resource_spans": []},
                )
                assert response.status_code == 401

    async def test_ingest_spans_allows_without_key_when_auth_disabled(self):
        """POST /api/ingest/spans without key → success (auth disabled)."""
        from agenttel_server.main import app

        with patch("agenttel_server.middleware.ingest_auth.settings") as mock_settings:
            mock_settings.auth_enabled = False

            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://test",
            ) as client:
                response = await client.post(
                    "/api/ingest/spans",
                    json={"spans": []},
                )
                assert response.status_code == 200


# ===================================================================
# Deploy Hardening
# ===================================================================


class TestHealthReadyEndpoint:
    """Health/ready returns 503 when DB is unreachable."""

    async def test_health_ready_returns_503_when_db_down(self):
        """/health/ready returns HTTP 503 when DB unreachable."""
        from agenttel_server.main import app

        with patch("agenttel_server.main.storage") as mock_storage:
            # Simulate DB failure
            mock_db = MagicMock()
            mock_db.execute = MagicMock(side_effect=Exception("Connection refused"))
            mock_storage.db = mock_db

            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://test",
            ) as client:
                response = await client.get("/health/ready")
                assert response.status_code == 503
                body = response.json()
                assert body["status"] == "not_ready"
                assert body["database"] == "unavailable"

    async def test_health_ready_returns_200_when_healthy(self):
        """/health/ready returns HTTP 200 with status='ready' when healthy."""
        from agenttel_server.main import app

        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            response = await client.get("/health/ready")
            assert response.status_code == 200
            body = response.json()
            assert body["status"] == "ready"
            assert body["database"] == "connected"
            assert "storage_backend" in body
            assert "scheduler_running" in body


class TestProductionConfigValidation:
    """Production config must hard-fail on misconfigurations."""

    def test_production_auth_disabled_raises(self):
        """Settings(environment='production', auth_enabled=False) raises ValueError."""
        with pytest.raises(ValueError, match="AUTH_ENABLED must be true"):
            Settings(
                environment="production",
                auth_enabled=False,
                storage_backend="postgres",
                redis_url="redis://localhost",
                frontend_url="https://app.example.com",
                default_admin_password="secure-password",
                demo_endpoints_enabled=False,
                jwt_secret_key="a-real-secret-key-that-is-secure",
            )

    def test_production_invalid_backend_raises(self):
        """Settings(environment='production', storage_backend='invalid') raises ValueError."""
        with pytest.raises(ValueError, match="STORAGE_BACKEND must be 'postgres'"):
            Settings(
                environment="production",
                auth_enabled=True,
                storage_backend="invalid",
                redis_url="redis://localhost",
                frontend_url="https://app.example.com",
                default_admin_password="secure-password",
                demo_endpoints_enabled=False,
                jwt_secret_key="a-real-secret-key-that-is-secure",
            )

    def test_production_demo_enabled_raises(self):
        """Demo endpoints must be disabled in production."""
        with pytest.raises(ValueError, match="DEMO_ENDPOINTS_ENABLED must be false"):
            Settings(
                environment="production",
                auth_enabled=True,
                storage_backend="postgres",
                redis_url="redis://localhost",
                frontend_url="https://app.example.com",
                default_admin_password="secure-password",
                demo_endpoints_enabled=True,
                jwt_secret_key="a-real-secret-key-that-is-secure",
            )

    def test_production_no_redis_raises(self):
        """Redis URL must be set in production."""
        with pytest.raises(ValueError, match="REDIS_URL must be set"):
            Settings(
                environment="production",
                auth_enabled=True,
                storage_backend="postgres",
                redis_url="",
                frontend_url="https://app.example.com",
                default_admin_password="secure-password",
                demo_endpoints_enabled=False,
                jwt_secret_key="a-real-secret-key-that-is-secure",
            )

    def test_production_default_admin_password_raises(self):
        """`admin` as the admin password is refused (in every environment)."""
        with pytest.raises(ValueError, match="DEFAULT_ADMIN_PASSWORD=admin is not allowed"):
            Settings(
                environment="production",
                auth_enabled=True,
                storage_backend="postgres",
                redis_url="redis://localhost",
                frontend_url="https://app.example.com",
                default_admin_password="admin",
                demo_endpoints_enabled=False,
                jwt_secret_key="a-real-secret-key-that-is-secure",
            )

    def test_production_no_frontend_url_raises(self):
        """Frontend URL must be set in production."""
        with pytest.raises(ValueError, match="FRONTEND_URL must be set"):
            Settings(
                environment="production",
                auth_enabled=True,
                storage_backend="postgres",
                redis_url="redis://localhost",
                frontend_url="",
                default_admin_password="secure-password",
                demo_endpoints_enabled=False,
                jwt_secret_key="a-real-secret-key-that-is-secure",
            )

    def test_development_allows_postgres(self):
        """Development mode allows postgres without error."""
        s = Settings(
            environment="development",
            storage_backend="postgres",
            auth_enabled=False,
        )
        assert s.storage_backend == "postgres"

    def test_valid_production_config_succeeds(self):
        """A fully valid production config should not raise."""
        s = Settings(
            environment="production",
            auth_enabled=True,
            storage_backend="postgres",
            redis_url="redis://localhost",
            frontend_url="https://app.example.com",
            default_admin_password="secure-password",
            demo_endpoints_enabled=False,
            jwt_secret_key="a-real-secret-key-that-is-secure",
        )
        assert s.environment == "production"


# ===================================================================
# Onboarding
# ===================================================================


class TestOnboardingVerifyTelemetry:
    """GET /api/onboarding/verify-telemetry returns checklist."""

    async def test_verify_telemetry_returns_checklist(self):
        """Returns checklist with all 4 fields."""
        from agenttel_server.main import app

        set_tenant_id("default")

        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            response = await client.get("/api/onboarding/verify-telemetry")
            assert response.status_code == 200
            body = response.json()
            data = body["data"]
            checklist = data["checklist"]
            assert "api_key_created" in checklist
            assert "telemetry_received" in checklist
            assert "services_discovered" in checklist
            assert "slos_proposed" in checklist
            assert "all_steps_complete" in data
            assert "services_count" in data
            assert "ingestion" in data

    async def test_empty_tenant_all_steps_incomplete(self):
        """Empty tenant → all_steps_complete=false, services_count=0."""
        import uuid as _uuid

        from agenttel_server.main import app

        # Use a fresh per-test tenant id (otherwise other tests that ran
        # under the same literal "empty-onboarding-tenant" would have left
        # services behind in the shared testcontainer).
        empty_tenant = f"empty-onboarding-{_uuid.uuid4().hex[:8]}"
        set_tenant_id(empty_tenant)

        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            # Propagate the tenant to the request handler — ContextVars do
            # not flow through ASGITransport.
            headers={"X-Test-Tenant": empty_tenant},
        ) as client:
            response = await client.get("/api/onboarding/verify-telemetry")
            body = response.json()
            data = body["data"]
            assert data["all_steps_complete"] is False
            assert data["services_count"] == 0

    async def test_tenant_with_services_has_discovered(self):
        """Tenant with seeded data → services_count > 0."""
        from agenttel_server.main import app

        # Seed data under "default" tenant (the API reads from default when
        # no auth token is provided and tenant middleware falls back)
        set_tenant_id("default")
        await storage.save_service(_make_service("onboarding-test-svc"))

        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            response = await client.get("/api/onboarding/verify-telemetry")
            body = response.json()
            data = body["data"]
            assert data["services_count"] >= 1
            assert data["checklist"]["services_discovered"] is True


class TestIngestionDiagnostics:
    """GET /api/diagnostics/ingestion returns summary."""

    async def test_diagnostics_returns_summary(self):
        """Returns summary + services list."""
        from agenttel_server.main import app

        set_tenant_id("default")

        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            response = await client.get("/api/diagnostics/ingestion?hours=24")
            assert response.status_code == 200
            body = response.json()
            data = body["data"]
            assert "services" in data
            assert "ingestion" in data
            assert "api_keys" in data
            assert "storage" in data
            assert data["lookback_hours"] == 24
