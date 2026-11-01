"""A cycle's tenant comes only from the scheduler: nothing a tenant saves can move a cycle to another tenant."""

from __future__ import annotations

from unittest.mock import MagicMock

from agenttel_server.agents.base import BaseAgent
from agenttel_server.agents.registry import agent_registry
from agenttel_server.models.agent import AgentConfig, AgentStatus
from agenttel_server.platform.context import get_tenant_id, is_install_tenant, set_tenant_id


class _Agent(BaseAgent):
    seen: list[str]

    def __init__(self, agent_id: str = "cycle-tenant-agent", **config) -> None:
        super().__init__(agent_id=agent_id, name="Cycle tenant", description="A stub", runtime=MagicMock())
        self.config = AgentConfig(**config)
        self.status = AgentStatus.RUNNING
        self.seen = []

    async def observe(self):
        self.seen.append(get_tenant_id())
        return {}

    async def reason(self, observations):
        return {}

    async def decide(self, analysis):
        return []

    async def act(self, action):
        return action


async def test_a_stored_tenant_id_doesnt_move_the_cycle(isolated_test_tenant):
    agent = _Agent(params={"tenant_id": "default"})
    set_tenant_id(isolated_test_tenant)

    await agent.run_cycle()

    assert agent.seen == [isolated_test_tenant]
    assert agent._get_tenant_id() == isolated_test_tenant
    assert is_install_tenant() is False


async def test_the_config_route_refuses_the_key(client):
    agent = _Agent(agent_id="cycle-tenant-route")
    agent_registry.register(agent)
    try:
        answer = await client.patch(f"/api/agents/{agent.id}/config", json={"params": {"tenant_id": "default"}})
    finally:
        agent_registry._agents.pop(agent.id, None)

    assert answer.status_code == 422, answer.text
    assert "default" not in answer.text


async def test_the_config_route_still_saves_other_params(client):
    agent = _Agent(agent_id="cycle-tenant-other")
    agent_registry.register(agent)
    try:
        answer = await client.patch(f"/api/agents/{agent.id}/config", json={"params": {"threshold": 3}})
    finally:
        agent_registry._agents.pop(agent.id, None)

    assert answer.status_code == 200, answer.text
