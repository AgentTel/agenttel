"""Agent registry — lifecycle management for all agents."""

from __future__ import annotations

import logging

from agenttel_server.agents.base import BaseAgent
from agenttel_server.models.agent import AgentConfig, AgentInfo

logger = logging.getLogger(__name__)


class AgentRegistry:
    """Tracks all registered agents, their status and capabilities."""

    def __init__(self) -> None:
        self._agents: dict[str, BaseAgent] = {}

    def register(self, agent: BaseAgent) -> None:
        self._agents[agent.id] = agent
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

    def update_config(self, agent_id: str, config: AgentConfig) -> bool:
        agent = self._agents.get(agent_id)
        if agent is None:
            return False
        agent.config = config
        return True

    def unregister(self, agent_id: str) -> bool:
        """Remove an agent from the registry."""
        agent = self._agents.pop(agent_id, None)
        if agent is None:
            return False
        if agent.status.value == "running":
            agent.stop()
        logger.info("Unregistered agent: %s (%s)", agent.name, agent.id)
        return True

    @property
    def running_agents(self) -> list[BaseAgent]:
        return [a for a in self._agents.values() if a.status.value == "running"]


# Singleton
agent_registry = AgentRegistry()
