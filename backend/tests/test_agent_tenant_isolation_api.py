"""End-to-end API tests for cross-tenant isolation on agent endpoints.

The acceptance criteria:

  An admin authed as tenant A receives zero foreign-tenant identifiers
  across GET /api/agents, GET /api/agents/{id}, and
  GET /api/agents/{id}/insights.

We swap the ``get_current_user`` dependency per-test to inject distinct
tenants — the auth dep also calls ``set_tenant_id`` inside the request task,
which is what wires the contextvar into route handlers.
"""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from agenttel_server.agents.base import BaseAgent
from agenttel_server.agents.memory import AgentMemory
from agenttel_server.agents.registry import agent_registry
from agenttel_server.auth.dependencies import get_current_user
from agenttel_server.auth.models import Role, UserResponse
from agenttel_server.main import app
from agenttel_server.models.agent import AgentAction
from agenttel_server.platform.context import get_tenant_id, set_tenant_id

pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------------------
# Stub agent + helpers
# ---------------------------------------------------------------------------


class _StubAgent(BaseAgent):
    def __init__(self, agent_id: str = "stub-agent-iso") -> None:
        super().__init__(
            agent_id=agent_id,
            name="Stub Iso Agent",
            description="Integration-test stub agent",
            runtime=MagicMock(),
        )
        # Attach a tenant-scoped memory so the agent surface includes the
        # AgentMemory layer too.
        self.memory = AgentMemory(agent_id)

    async def observe(self):
        return {}

    async def reason(self, observations):
        return {}

    async def decide(self, analysis):
        return []

    async def act(self, action):
        return action


def _make_user(tenant_id: str, username: str) -> UserResponse:
    return UserResponse(
        id=f"user-{tenant_id}",
        username=username,
        email=f"{username}@example.com",
        role=Role.ADMIN,
        tenant_id=tenant_id,
        created_at=datetime.now(timezone.utc).isoformat(),
    )


def _user_factory(tenant_id: str, username: str):
    """Build an override of ``get_current_user`` that pins a tenant context."""

    async def _override() -> UserResponse:
        set_tenant_id(tenant_id)
        return _make_user(tenant_id, username)

    return _override


def _seed_action(agent: _StubAgent, tenant_id: str, action_id: str, **kw) -> None:
    set_tenant_id(tenant_id)
    a = AgentAction(
        id=action_id,
        agent_id=agent.id,
        action_type=kw.get("action_type", "test_action"),
        description=kw.get("description", f"Action {action_id} for {tenant_id}"),
        params=kw.get("params", {"service": f"svc-{tenant_id}"}),
        status=kw.get("status", "executed"),
        tenant_id=get_tenant_id(),
    )
    agent._append_action(a)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def stub_agent():
    """Register a stub agent into the global registry for the test, then unregister."""
    agent = _StubAgent("stub-agent-iso")
    agent_registry.register(agent)
    try:
        yield agent
    finally:
        agent_registry.unregister(agent.id)


@pytest.fixture
async def http_client():
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as ac:
        yield ac


# ---------------------------------------------------------------------------
# Tests — recent_actions leakage on agent endpoints
# ---------------------------------------------------------------------------


class TestAgentEndpointsTenantIsolation:
    """Auth dep switches tenant per request — endpoint output must follow."""

    async def test_list_agents_returns_only_current_tenant_actions(
        self, http_client, stub_agent,
    ):
        _seed_action(stub_agent, "tenant-a", "a-1")
        _seed_action(stub_agent, "tenant-a", "a-2")
        _seed_action(stub_agent, "tenant-b", "b-1")

        # Tenant A's session
        app.dependency_overrides[get_current_user] = _user_factory("tenant-a", "admin-a")
        try:
            r = await http_client.get("/api/agents")
            assert r.status_code == 200
            agents = r.json()["data"]
            stub = next(a for a in agents if a["id"] == stub_agent.id)
            ids = {a["id"] for a in stub["recent_actions"]}
            assert ids == {"a-1", "a-2"}
            # No tenant_id leakage either
            for a in stub["recent_actions"]:
                assert a["tenant_id"] == "tenant-a"
        finally:
            app.dependency_overrides.pop(get_current_user, None)

        # Tenant B's session
        app.dependency_overrides[get_current_user] = _user_factory("tenant-b", "admin-b")
        try:
            r = await http_client.get("/api/agents")
            assert r.status_code == 200
            agents = r.json()["data"]
            stub = next(a for a in agents if a["id"] == stub_agent.id)
            ids = {a["id"] for a in stub["recent_actions"]}
            assert ids == {"b-1"}
            for a in stub["recent_actions"]:
                assert a["tenant_id"] == "tenant-b"
        finally:
            app.dependency_overrides.pop(get_current_user, None)

    async def test_get_agent_detail_isolates_recent_actions(
        self, http_client, stub_agent,
    ):
        _seed_action(stub_agent, "tenant-a", "a-1", description="A's secret op")
        _seed_action(stub_agent, "tenant-b", "b-1", description="B's secret op")

        app.dependency_overrides[get_current_user] = _user_factory("tenant-a", "admin-a")
        try:
            r = await http_client.get(f"/api/agents/{stub_agent.id}")
            assert r.status_code == 200
            data = r.json()["data"]
            descs = [a["description"] for a in data["recent_actions"]]
            assert "A's secret op" in descs
            assert "B's secret op" not in descs
        finally:
            app.dependency_overrides.pop(get_current_user, None)

    async def test_generic_insights_fallback_isolates_recent_actions(
        self, http_client, stub_agent,
    ):
        """Generic insights endpoint embeds agent.info — must be filtered."""
        _seed_action(stub_agent, "tenant-a", "a-1")
        _seed_action(stub_agent, "tenant-b", "b-1")

        app.dependency_overrides[get_current_user] = _user_factory("tenant-b", "admin-b")
        try:
            r = await http_client.get(f"/api/agents/{stub_agent.id}/insights")
            assert r.status_code == 200
            data = r.json()["data"]
            ids = {a["id"] for a in data["agent"]["recent_actions"]}
            assert ids == {"b-1"}
        finally:
            app.dependency_overrides.pop(get_current_user, None)

    async def test_accuracy_endpoint_returns_none_for_empty_tenant(
        self, http_client, stub_agent,
    ):
        """A tenant with no actions must get ``overall: null``, not 100.0."""
        # Seed only tenant-a; tenant-b stays empty
        _seed_action(stub_agent, "tenant-a", "a-1", status="executed")

        app.dependency_overrides[get_current_user] = _user_factory("tenant-b", "admin-b")
        try:
            r = await http_client.get(f"/api/agents/{stub_agent.id}/execution-stats")
            assert r.status_code == 200
            d = r.json()["data"]
            assert d["total_actions"] == 0
            assert d["overall"] is None
            assert d["sample_size_sufficient"] is False
        finally:
            app.dependency_overrides.pop(get_current_user, None)

    async def test_accuracy_endpoint_scopes_to_current_tenant(
        self, http_client, stub_agent,
    ):
        # Tenant A: 2 successes, 0 failures
        _seed_action(stub_agent, "tenant-a", "a-1", status="executed")
        _seed_action(stub_agent, "tenant-a", "a-2", status="approved")
        # Tenant B: 0 successes, 1 failure
        _seed_action(stub_agent, "tenant-b", "b-1", status="failed")

        app.dependency_overrides[get_current_user] = _user_factory("tenant-a", "admin-a")
        try:
            r = await http_client.get(f"/api/agents/{stub_agent.id}/execution-stats")
            assert r.status_code == 200
            d = r.json()["data"]
            assert d["total_actions"] == 2
            assert d["successful_actions"] == 2
            assert d["overall"] == 100.0
        finally:
            app.dependency_overrides.pop(get_current_user, None)

        app.dependency_overrides[get_current_user] = _user_factory("tenant-b", "admin-b")
        try:
            r = await http_client.get(f"/api/agents/{stub_agent.id}/execution-stats")
            assert r.status_code == 200
            d = r.json()["data"]
            assert d["total_actions"] == 1
            assert d["successful_actions"] == 0
            assert d["overall"] == 0.0
        finally:
            app.dependency_overrides.pop(get_current_user, None)

    async def test_recent_actions_count_scoped_per_tenant_via_api(
        self, http_client, stub_agent,
    ):
        _seed_action(stub_agent, "tenant-a", "a-1")
        _seed_action(stub_agent, "tenant-a", "a-2")
        _seed_action(stub_agent, "tenant-b", "b-1")

        app.dependency_overrides[get_current_user] = _user_factory("tenant-a", "admin-a")
        try:
            r = await http_client.get(f"/api/agents/{stub_agent.id}")
            assert r.status_code == 200
            assert len(r.json()["data"]["recent_actions"]) == 2
        finally:
            app.dependency_overrides.pop(get_current_user, None)

        app.dependency_overrides[get_current_user] = _user_factory("tenant-b", "admin-b")
        try:
            r = await http_client.get(f"/api/agents/{stub_agent.id}")
            assert r.status_code == 200
            assert len(r.json()["data"]["recent_actions"]) == 1
        finally:
            app.dependency_overrides.pop(get_current_user, None)

    async def test_repro_from_issue_no_foreign_tenant_services_leaked(
        self, http_client, stub_agent,
    ):
        """Direct repro of the issue's example payload.

        Tenant A authed; expects to see only services owned by tenant A.
        """
        _seed_action(
            stub_agent, "tenant-a", "a-1",
            params={"service": "storefront-web"},
        )
        _seed_action(
            stub_agent, "tenant-b", "b-1",
            params={"service": "merchant-portal"},
        )
        _seed_action(
            stub_agent, "tenant-b", "b-2",
            params={"service": "ledger-service"},
        )

        app.dependency_overrides[get_current_user] = _user_factory("tenant-a", "admin-a")
        try:
            r = await http_client.get("/api/agents")
            agents = r.json()["data"]
            stub = next(a for a in agents if a["id"] == stub_agent.id)
            services = {a["params"].get("service") for a in stub["recent_actions"]}
            assert "storefront-web" in services
            assert "merchant-portal" not in services
            assert "ledger-service" not in services
        finally:
            app.dependency_overrides.pop(get_current_user, None)
