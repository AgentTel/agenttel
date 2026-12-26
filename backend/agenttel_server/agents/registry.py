"""Agent registry — lifecycle management for all agents."""

from __future__ import annotations

import asyncio
import logging

from agenttel_server.agents.base import BaseAgent
from agenttel_server.models.agent import AgentConfig, AgentInfo
from agenttel_server.platform.approval import register_executor, unregister_executor

logger = logging.getLogger(__name__)


class AgentRegistry:
    """Tracks all registered agents, their status and capabilities."""

    def __init__(self) -> None:
        self._agents: dict[str, BaseAgent] = {}

    def register(self, agent: BaseAgent) -> None:
        self._agents[agent.id] = agent
        # Approved actions for this agent run through it, when they have what they need, its requests' notice
        # names it, and its requests keep the SLO and freeze it says their ask is about (platform/approval.py).
        # A plugin's agent that isn't a BaseAgent may say no needs, and name none.
        register_executor(
            agent.id, agent.execute, name=agent.name, needs=getattr(agent, "action_needs", None),
            ask_slo=getattr(agent, "ask_slo", None),
        )
        logger.info("Registered agent: %s (%s)", agent.name, agent.id)

    def get(self, agent_id: str) -> BaseAgent | None:
        return self._agents.get(agent_id)

    def get_agent(self, agent_id: str) -> BaseAgent | None:
        return self._agents.get(agent_id)

    def list_all(self) -> list[AgentInfo]:
        """All agents, ordered by display_order (registration order breaks ties)."""
        agents = sorted(self._agents.values(), key=lambda a: getattr(a, "display_order", 100))
        return [agent.info for agent in agents]

    def start_agent(self, agent_id: str) -> bool:
        agent = self._agents.get(agent_id)
        if agent is None:
            return False
        agent.start()
        return True

    def stop_agent(self, agent_id: str) -> bool:
        agent = self._agents.get(agent_id)
        if agent is None:
            return False
        agent.stop()
        return True

    async def save_config(self, agent_id: str, config: AgentConfig, *, updated_by: str | None) -> bool:
        """Save the current tenant's settings for an agent; they apply from its next run."""
        from agenttel_server.data.storage import storage
        from agenttel_server.platform.context import get_tenant_id

        agent = self._agents.get(agent_id)
        if agent is None:
            return False
        await storage.save_agent_settings(get_tenant_id(), agent_id, config, updated_by)
        agent.config = config
        return True

    async def reload_configs(self) -> None:
        """Load every tenant's saved settings into the agents (each scheduler tick),
        so a change made through any worker reaches all of them."""
        from agenttel_server.data.storage import storage

        saved = await storage.list_all_agent_settings()
        for agent in self._agents.values():
            agent.load_configs({tenant: config for (tenant, agent_id), config in saved.items() if agent_id == agent.id})

    async def load_saved_settings(self) -> None:
        """Put the current tenant's saved settings in its agents' copies: what a route shows
        or decides is what the worker runs by. An api process doesn't run the scheduler's
        reload, so without this its copies are whatever it last saved itself."""
        from agenttel_server.data.storage import storage
        from agenttel_server.platform.context import get_tenant_id

        saved = await storage.list_agent_settings(get_tenant_id())
        for agent in self._agents.values():
            config = saved.get(agent.id)
            if config is not None:
                agent.config = config

    async def read_shared_breakers(self) -> None:
        """Each agent's cycle breaker for the current tenant, as the process running its cycles last wrote it
        (agents/breaker.py): an api process runs none itself, so without this its agents never read error."""
        from agenttel_server.platform.context import get_tenant_id

        tenant_id = get_tenant_id()
        breakers = [agent.breaker for agent in self._agents.values() if hasattr(agent, "breaker")]
        await asyncio.gather(*(breaker.refresh_shared(tenant_id) for breaker in breakers))

    def unregister(self, agent_id: str) -> bool:
        """Remove an agent from the registry."""
        agent = self._agents.pop(agent_id, None)
        if agent is None:
            return False
        unregister_executor(agent_id)
        if agent.status.value == "running":
            agent.stop()
        logger.info("Unregistered agent: %s (%s)", agent.name, agent.id)
        return True

    @property
    def running_agents(self) -> list[BaseAgent]:
        return [a for a in self._agents.values() if a.status.value == "running"]


# Singleton
agent_registry = AgentRegistry()
