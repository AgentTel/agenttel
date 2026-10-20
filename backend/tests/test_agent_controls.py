"""Agent controls: settings saved per tenant, Stop and Disabled that stick, role
checks, and manual deploy freezes.

    API (start / stop / PATCH config) ──▶ agent_settings (tenant, agent)
                                              │ reloaded every tick
    scheduler: for each tenant ─▶ runs only if enabled and policy != disabled
"""

from __future__ import annotations

import asyncio
import uuid
from unittest.mock import MagicMock

import pytest

from agenttel_server.agents.base import BaseAgent
from agenttel_server.agents.registry import agent_registry
from agenttel_server.agents.scheduler import AgentScheduler
from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import Role, UserCreate
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.core.audit import audit_logger
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentAction, AgentStatus
from agenttel_server.platform.context import get_tenant_id


class _Memory:
    """The part of AgentMemory the freeze routes use."""

    def __init__(self) -> None:
        self.data: dict[str, object] = {}

    def get(self, key: str, default: object = None) -> object:
        return self.data.get(key, default)

    async def set(self, key: str, value: object) -> None:
        self.data[key] = value


class _StubAgent(BaseAgent):
    def __init__(self, agent_id: str) -> None:
        super().__init__(agent_id=agent_id, name="Stub", description="Test agent", runtime=MagicMock())
        self.memory = _Memory()
        self.runs: list[str] = []  # the tenant of each cycle

    async def observe(self) -> dict[str, object]:
        self.runs.append(get_tenant_id())
        return {}

    async def reason(self, observations: dict[str, object]) -> dict[str, object]:
        return {}

    async def decide(self, analysis: dict[str, object]) -> list[AgentAction]:
        return []

    async def act(self, action: AgentAction) -> AgentAction:
        return action


@pytest.fixture
def error_budget_agent():
    """A stand-in Error Budget agent in the registry (restores any real one)."""
    previous = agent_registry.get("error-budget-agent")
    agent = _StubAgent("error-budget-agent")
    agent_registry._agents["error-budget-agent"] = agent
    yield agent
    if previous is None:
        agent_registry._agents.pop("error-budget-agent", None)
    else:
        agent_registry._agents["error-budget-agent"] = previous


@pytest.fixture
def stub_agent():
    """A started agent in the registry; whether it runs is up to each tenant's settings."""
    agent = _StubAgent(f"stub-{uuid.uuid4().hex[:6]}")
    agent.status = AgentStatus.RUNNING
    agent_registry._agents[agent.id] = agent
    yield agent
    agent_registry._agents.pop(agent.id, None)


async def _one_tick(monkeypatch, agent: _StubAgent, tenants: list[str], trigger: bool = False) -> list[str]:
    """Run one scheduler tick with only this agent registered; return the tenants it ran for."""
    monkeypatch.setattr(agent_registry, "_agents", {agent.id: agent})
    scheduler = AgentScheduler()

    async def tenant_ids() -> list[str]:
        return tenants

    monkeypatch.setattr(scheduler, "_get_tenant_ids", tenant_ids)
    if trigger:
        scheduler.trigger_agent(agent.id)
    agent.runs.clear()
    task = asyncio.create_task(scheduler.run())
    await asyncio.sleep(0.3)  # the first tick runs at once, then waits a second
    scheduler.stop()
    await task
    return list(agent.runs)


async def _status(client, agent_id: str, tenant: str | None = None) -> str:
    headers = {"X-Test-Tenant": tenant} if tenant else None
    agents = (await client.get("/api/agents", headers=headers)).json()["data"]
    return next(a["status"] for a in agents if a["id"] == agent_id)


# --- settings that stick -----------------------------------------------------------


async def test_stop_sticks_across_ticks_and_a_restart(client, stub_agent, isolated_test_tenant, monkeypatch):
    tenant = isolated_test_tenant
    assert await _one_tick(monkeypatch, stub_agent, [tenant]) == [tenant]

    resp = await client.post(f"/api/agents/{stub_agent.id}/stop")
    assert resp.json()["data"]["status"] == "stopped"
    assert await _status(client, stub_agent.id) == "stopped"
    assert await _one_tick(monkeypatch, stub_agent, [tenant]) == []
    assert await _one_tick(monkeypatch, stub_agent, [tenant]) == []

    # A restart loses what's in memory; the next tick loads the saved settings.
    stub_agent.load_configs({})
    assert stub_agent.config.enabled is True
    assert await _one_tick(monkeypatch, stub_agent, [tenant]) == []
    assert stub_agent.config.enabled is False

    resp = await client.post(f"/api/agents/{stub_agent.id}/start")
    assert resp.json()["data"]["status"] == "running"
    assert await _one_tick(monkeypatch, stub_agent, [tenant]) == [tenant]


async def test_first_run_is_not_held_back_by_a_long_interval(stub_agent, isolated_test_tenant, monkeypatch):
    """Monotonic time starts at boot, so on a fresh machine it can be below the interval."""
    import types

    from agenttel_server.agents import scheduler

    # Only the scheduler's clock: asyncio needs the real one.
    monkeypatch.setattr(scheduler, "time", types.SimpleNamespace(monotonic=lambda: 5.0))
    stub_agent.config = stub_agent.config.model_copy(update={"loop_interval_seconds": 3600})
    assert await _one_tick(monkeypatch, stub_agent, [isolated_test_tenant]) == [isolated_test_tenant]


async def test_a_trigger_does_not_run_a_stopped_agent(client, stub_agent, isolated_test_tenant, monkeypatch):
    await client.post(f"/api/agents/{stub_agent.id}/stop")
    assert await _one_tick(monkeypatch, stub_agent, [isolated_test_tenant], trigger=True) == []


async def test_disabled_policy_means_the_agent_does_not_run(client, stub_agent, isolated_test_tenant, monkeypatch):
    resp = await client.patch(f"/api/agents/{stub_agent.id}/config", json={"policy": "disabled"})
    assert resp.status_code == 200
    assert await _status(client, stub_agent.id) == "stopped"
    assert await _one_tick(monkeypatch, stub_agent, [isolated_test_tenant]) == []

    await client.patch(f"/api/agents/{stub_agent.id}/config", json={"policy": "require-approval"})
    assert await _one_tick(monkeypatch, stub_agent, [isolated_test_tenant]) == [isolated_test_tenant]


async def test_each_tenant_runs_on_its_own_settings(client, stub_agent, isolated_test_tenant, monkeypatch):
    other = f"test_{uuid.uuid4().hex[:8]}"
    await client.post(f"/api/agents/{stub_agent.id}/stop")  # this test's tenant only
    await client.patch(
        f"/api/agents/{stub_agent.id}/config", json={"loop_interval_seconds": 600}, headers={"X-Test-Tenant": other},
    )

    assert await _one_tick(monkeypatch, stub_agent, [isolated_test_tenant, other]) == [other]
    assert await _status(client, stub_agent.id) == "stopped"
    assert await _status(client, stub_agent.id, tenant=other) == "running"
    saved = await storage.list_agent_settings(other)
    assert saved[stub_agent.id].loop_interval_seconds == 600
    assert saved[stub_agent.id].enabled is True


async def test_settings_changes_are_audited(client, stub_agent):
    await client.patch(f"/api/agents/{stub_agent.id}/config", json={"policy": "auto-approve"})
    await client.post(f"/api/agents/{stub_agent.id}/stop")
    descriptions = [e.description for e in await audit_logger.list_entries(agent_id=stub_agent.id)]
    assert "Settings changed (policy) by admin" in descriptions
    assert "Stopped by admin" in descriptions


async def test_scheduler_keeps_the_last_settings_if_they_cannot_be_loaded(stub_agent, monkeypatch):
    stub_agent.config = stub_agent.config.model_copy(update={"enabled": False})

    async def fail() -> None:
        raise ConnectionError("database down")

    monkeypatch.setattr(agent_registry, "reload_configs", fail)
    await AgentScheduler()._reload_settings()
    assert stub_agent.config.enabled is False


# --- role checks -----------------------------------------------------------------

_CONTROLS = [
    ("post", "/api/agents/{agent}/start", None),
    ("post", "/api/agents/{agent}/stop", None),
    ("patch", "/api/agents/{agent}/config", {"policy": "auto-approve"}),
    ("post", "/api/agents/{agent}/dry-run", None),
    ("post", "/api/agents/slo-agent/analyze-service", {"service_name": "checkout"}),
    ("post", "/api/agents/error-budget-agent/services/checkout/freeze", None),
    ("post", "/api/agents/error-budget-agent/services/checkout/unfreeze", None),
    ("post", "/api/error-budget/services/checkout/freeze", {}),
    ("post", "/api/error-budget/services/checkout/unfreeze", {}),
    ("post", "/api/error-budget/services/checkout/override", None),
    ("put", "/api/error-budget/services/checkout/thresholds", {}),
]


@pytest.fixture
async def as_role(isolated_test_tenant, monkeypatch):
    """Auth on; returns a bearer header for a new user with the given role in this tenant."""
    monkeypatch.setattr(settings, "auth_enabled", True)
    await auth_storage.initialize(storage.db)

    async def header(role: Role) -> dict[str, str]:
        name = f"u{uuid.uuid4().hex[:10]}"
        user = await auth_storage.create_user(UserCreate(
            username=name, password="a-test-password-1", email=f"{name}@test.local",
            role=role, tenant_id=isolated_test_tenant,
        ))
        token = JWTManager(settings.jwt_secret_key).create_access_token(user.id, name, role.value, isolated_test_tenant)
        return {"Authorization": f"Bearer {token}"}

    return header


@pytest.mark.parametrize(("method", "path", "body"), _CONTROLS)
async def test_viewers_cannot_use_agent_controls(client, stub_agent, error_budget_agent, as_role, method, path, body):
    headers = await as_role(Role.VIEWER)
    resp = await client.request(method, path.format(agent=stub_agent.id), json=body, headers=headers)
    assert resp.status_code == 403, resp.text
    assert (await client.get("/api/agents", headers=headers)).status_code == 200  # reads stay open


@pytest.mark.parametrize(("method", "path", "body"), _CONTROLS)
@pytest.mark.parametrize("role", [Role.OPERATOR, Role.ADMIN])
async def test_operators_and_admins_can(client, stub_agent, error_budget_agent, as_role, method, path, body, role):
    headers = await as_role(role)
    resp = await client.request(method, path.format(agent=stub_agent.id), json=body, headers=headers)
    assert resp.status_code not in (401, 403), resp.text


# --- manual freezes ---------------------------------------------------------------


@pytest.mark.parametrize("prefix", ["/api/error-budget", "/api/agents/error-budget-agent"])
async def test_freeze_and_unfreeze_are_saved_and_audited(client, error_budget_agent, prefix):
    body = {"initiated_by": "test-user"} if prefix == "/api/error-budget" else None

    resp = await client.post(f"{prefix}/services/checkout/freeze", json=body)
    assert resp.status_code == 200, resp.text
    assert error_budget_agent.memory.get("freeze_active_checkout")["reason"] == "manual"

    resp = await client.post(f"{prefix}/services/checkout/unfreeze", json=body)
    assert resp.status_code == 200, resp.text
    assert error_budget_agent.memory.get("freeze_active_checkout") is None

    actions = [e.action_type for e in await audit_logger.list_entries(agent_id="error-budget-agent")]
    assert {"enforce_deployment_freeze", "lift_deployment_freeze"} <= set(actions)


async def test_override_creates_an_approval_request(client, monkeypatch):
    from agenttel_server.agents.error_budget import ErrorBudgetAgent
    from agenttel_server.platform.approval import approval_workflow

    monkeypatch.setitem(agent_registry._agents, "error-budget-agent", ErrorBudgetAgent())
    resp = await client.post("/api/error-budget/services/checkout/override")
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["approval_status"] == "pending_approval"
    pending = await approval_workflow.list_pending()
    assert [r.action_type for r in pending] == ["override_deployment_freeze"]
