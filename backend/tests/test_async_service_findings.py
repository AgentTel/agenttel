"""``BaseAgent.service_findings`` may be a plain ``def`` or ``async def``: GET /api/agents/insights takes both."""

from __future__ import annotations

import pytest

from agenttel_server.agents import memory as memory_module
from agenttel_server.agents.base import BaseAgent
from agenttel_server.agents.memory import AgentMemory
from agenttel_server.agents.registry import AgentRegistry
from agenttel_server.api import agents as agents_api
from agenttel_server.models.agent import AgentAction
from agenttel_server.platform.context import clear_tenant_id, set_tenant_id


def finding(agent: str, severity: str, service: str = "checkout") -> dict:
    return {
        "agent": agent, "type": "test", "severity": severity, "service": service, "summary": severity, "data": {},
    }


class QuietAgent(BaseAgent):
    """An agent with nothing to do, and the base's service_findings."""

    def __init__(self, agent_id: str) -> None:
        super().__init__(agent_id, agent_id, "A test agent")
        self.memory = AgentMemory(agent_id)

    async def observe(self) -> dict[str, object]:
        return {}

    async def reason(self, observations: dict[str, object]) -> dict[str, object]:
        return {}

    async def decide(self, analysis: dict[str, object]) -> list[AgentAction]:
        return []

    async def act(self, action: AgentAction) -> AgentAction:
        return action


class SyncAgent(QuietAgent):
    def service_findings(self, service: str | None) -> list[dict] | None:
        return [finding(self.id, "warning"), finding(self.id, "low")]


class AsyncAgent(QuietAgent):
    async def service_findings(self, service: str | None) -> list[dict] | None:
        return [finding(self.id, "info"), finding(self.id, "critical")]


class StoredAgent(QuietAgent):
    """Its findings are in its memory, read from storage when asked for."""

    async def service_findings(self, service: str | None) -> list[dict] | None:
        stored = await self.memory.aget("findings", [])
        return [item for item in stored if service is None or item["service"] == service]


class SyncNoneAgent(QuietAgent):
    def service_findings(self, service: str | None) -> list[dict] | None:
        return None


class AsyncNoneAgent(QuietAgent):
    async def service_findings(self, service: str | None) -> list[dict] | None:
        return None


@pytest.fixture(autouse=True)
def tenant():
    set_tenant_id("tenant-a")
    yield
    clear_tenant_id()


@pytest.fixture
def registry(monkeypatch) -> AgentRegistry:
    agents = AgentRegistry()
    monkeypatch.setattr(agents_api, "agent_registry", agents)
    return agents


async def insights(service: str | None = "checkout") -> list[tuple[str, str]]:
    result = await agents_api.get_aggregated_insights(service)
    assert result["error"] is None
    return [(item["agent"], item["severity"]) for item in result["data"]]


async def test_async_findings_are_sorted_with_the_rest(registry):
    registry.register(SyncAgent("sync"))
    registry.register(AsyncAgent("async"))
    assert await insights() == [("async", "critical"), ("sync", "warning"), ("async", "info"), ("sync", "low")]


async def test_a_sync_override_still_works(registry):
    registry.register(SyncAgent("sync"))
    assert await insights() == [("sync", "warning"), ("sync", "low")]


async def test_async_findings_can_be_read_from_storage(registry, monkeypatch):
    class Storage:
        async def load_agent_memory(self, agent_id: str, tenant_id: str) -> dict[str, dict[str, object]]:
            assert (agent_id, tenant_id) == ("stored", "tenant-a")
            return {tenant_id: {"findings": [
                finding(agent_id, "high"), finding(agent_id, "critical", service="payments"),
            ]}}

    monkeypatch.setattr(memory_module, "_storage", Storage)
    registry.register(StoredAgent("stored"))
    assert await insights("checkout") == [("stored", "high")]


@pytest.mark.parametrize("agent", [QuietAgent, SyncNoneAgent, AsyncNoneAgent])
async def test_none_falls_back_to_the_built_in_view(registry, agent):
    slo_agent = agent("slo-agent")
    slo_agent.memory.set_sync("active_alerts", [{"service_name": "checkout", "severity": "high", "message": "Burning"}])
    registry.register(slo_agent)
    assert await insights() == [("slo-agent", "high")]
