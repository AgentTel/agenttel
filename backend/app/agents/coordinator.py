"""Inter-agent communication — message bus for agent-to-agent queries."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime

logger = logging.getLogger(__name__)


@dataclass
class AgentMessage:
    """A message from one agent to another."""

    from_agent: str
    to_agent: str
    query: str
    params: dict[str, object] = field(default_factory=dict)
    timestamp: datetime = field(default_factory=datetime.utcnow)


@dataclass
class AgentResponse:
    """Response to an agent query."""

    from_agent: str
    data: dict[str, object] = field(default_factory=dict)
    error: str | None = None


class AgentCoordinator:
    """In-process message bus for agent-to-agent communication.

    MVP: Simple async queues.  Production: Redis Streams.
    """

    def __init__(self) -> None:
        self._handlers: dict[str, object] = {}  # agent_id -> handler callable
        self._message_log: list[AgentMessage] = []

    def register_handler(
        self,
        agent_id: str,
        handler: object,
    ) -> None:
        """Register a message handler for an agent."""
        self._handlers[agent_id] = handler

    async def send(self, message: AgentMessage) -> AgentResponse:
        """Send a message to another agent and await response."""
        self._message_log.append(message)
        handler = self._handlers.get(message.to_agent)
        if handler is None:
            return AgentResponse(
                from_agent=message.to_agent,
                error=f"Agent {message.to_agent} has no registered handler",
            )

        try:
            if asyncio.iscoroutinefunction(handler):
                result = await handler(message)
            else:
                result = handler(message)  # type: ignore[operator]
            return AgentResponse(from_agent=message.to_agent, data=result or {})
        except Exception as e:
            logger.exception("Error handling message to %s", message.to_agent)
            return AgentResponse(from_agent=message.to_agent, error=str(e))

    @property
    def recent_messages(self) -> list[AgentMessage]:
        return self._message_log[-50:]


# Singleton
coordinator = AgentCoordinator()
