"""An agent works for the tenant in context, and no setting can point it at another.

    scheduler: set_tenant_id(B) ──▶ agent.run_cycle() ──▶ B's rows, and only B's
    PATCH .../config {"params": {"tenant_id": "A"}} ──▶ 422, nothing saved
    a row saved before that refusal ──▶ the key is dropped when it is read

``config.params["tenant_id"]`` used to win over the context, so a tenant's admin could run an
agent in another tenant, past that tenant's stop, and reach its external tools.
"""

from __future__ import annotations

import uuid
from unittest.mock import MagicMock

import pytest

from agenttel_server.agents.base import BaseAgent
from agenttel_server.agents.registry import agent_registry
from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import Role, UserCreate
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.core.audit import audit_logger
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentAction, AgentConfig, AgentConfigUpdate
from agenttel_server.models.capabilities import AgentTool, ToolCallContext, ToolSideEffect
from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.platform.gate_scope import in_the_gate

AGENT_ID = "tenant-test-agent"


class _Agent(BaseAgent):
    """Each cycle writes one audit row, so a cycle's tenant shows in that tenant's rows."""

    def __init__(self) -> None:
        super().__init__(agent_id=AGENT_ID, name="Stub", description="Test agent", runtime=MagicMock())
        self.memory = None
        self.runs: list[str] = []

    async def observe(self) -> dict[str, object]:
        self.runs.append(get_tenant_id())
        return {"tick": len(self.runs)}

    async def reason(self, observations: dict[str, object]) -> dict[str, object]:
        return {"tick": observations["tick"]}

    async def decide(self, analysis: dict[str, object]) -> list[AgentAction]:
        return [AgentAction(id=str(uuid.uuid4()), agent_id=self.id, action_type="note", description="A note", tenant_id=get_tenant_id())]

    async def act(self, action: AgentAction) -> AgentAction:
        with in_the_gate(self.id):  # a stand-in for the gate: the row is the action's
            await audit_logger.log_action(self.id, "note", "A note")
        action.status = "executed"
        return action


@pytest.fixture
def agent():
    stub = _Agent()
    stub.start()
    agent_registry._agents[AGENT_ID] = stub
    yield stub
    agent_registry._agents.pop(AGENT_ID, None)


def _tenant() -> str:
    return f"t-{uuid.uuid4().hex[:8]}"


async def _rows_in(tenant: str) -> int:
    set_tenant_id(tenant)
    return await storage.count_audit_entries(agent_id=AGENT_ID)


async def _admin(tenant: str) -> dict[str, str]:
    name = f"u{uuid.uuid4().hex[:10]}"
    user = await auth_storage.create_user(UserCreate(
        username=name, password="a-test-password-1", email=f"{name}@test.local", role=Role.ADMIN, tenant_id=tenant,
    ))
    return {"Authorization": f"Bearer {JWTManager(settings.jwt_secret_key).create_access_token(user.id, name, 'admin', tenant)}"}


async def test_a_setting_cant_move_a_cycle_to_another_tenant(agent):
    a, b = _tenant(), _tenant()
    set_tenant_id(b)
    agent.config = agent.config.model_copy(update={"params": {"tenant_id": a}})

    assert agent._get_tenant_id() == b
    await agent.run_cycle()

    assert agent.runs == [b]
    assert get_tenant_id() == b
    assert await _rows_in(a) == 0
    assert await _rows_in(b) >= 1


async def test_a_setting_cant_reach_another_tenants_external_tool(agent):
    from pydantic import BaseModel

    from agenttel_server.agents.capabilities import capability_registry

    class Empty(BaseModel):
        pass

    called: list[str] = []

    async def handler(_input: Empty, context: ToolCallContext) -> Empty:
        called.append(context.tenant_id)
        return Empty()

    a, b = _tenant(), _tenant()
    capability_registry.register_tools("external:theirs", [AgentTool(
        name="their_tool", description="Their own external tool", input_schema=Empty, output_schema=Empty,
        handler=handler, side_effects=ToolSideEffect.WRITE,
    )], tenant_id=a)
    try:
        set_tenant_id(b)
        agent.config = agent.config.model_copy(update={"params": {"tenant_id": a}})
        result = await agent.call_tool("external:theirs", "their_tool")
        assert result.success is False
        assert called == []
        assert agent.discover_tools("their tool") == []
    finally:
        capability_registry.unregister_tools("external:theirs", tenant_id=a)


def test_the_setting_is_refused():
    with pytest.raises(ValueError, match="tenant_id"):
        AgentConfigUpdate(params={"tenant_id": "someone-else"})
    assert AgentConfigUpdate(params={"threshold": 3}).params == {"threshold": 3}


async def test_patching_it_is_a_422_and_nothing_runs_in_the_other_tenant(client, agent, monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    await auth_storage.initialize(storage.db)
    a, b = _tenant(), _tenant()

    resp = await client.patch(
        f"/api/agents/{AGENT_ID}/config",
        json={"params": {"tenant_id": a}, "loop_interval_seconds": 10},
        headers=await _admin(b),
    )

    assert resp.status_code == 422, resp.text
    assert await storage.list_agent_settings(b) == {}

    set_tenant_id(b)
    await agent.run_cycle()
    assert agent.runs == [b]
    assert await _rows_in(a) == 0


async def test_a_row_saved_before_the_refusal_is_read_without_it():
    tenant = _tenant()
    await storage.save_agent_settings(
        tenant, AGENT_ID, AgentConfig(params={"tenant_id": "someone-else", "threshold": 3}), "someone",
    )

    assert (await storage.list_agent_settings(tenant))[AGENT_ID].params == {"threshold": 3}
    assert (await storage.list_all_agent_settings())[(tenant, AGENT_ID)].params == {"threshold": 3}
