"""Agent controls: manual deploy freezes from the API."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from agenttel_server.agents.base import BaseAgent
from agenttel_server.agents.registry import agent_registry
from agenttel_server.core.audit import audit_logger
from agenttel_server.models.agent import AgentAction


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

    async def observe(self) -> dict[str, object]:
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
