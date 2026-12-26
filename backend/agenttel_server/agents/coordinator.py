"""Inter-agent communication — message bus for agent-to-agent queries and pub/sub events."""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum

from agenttel_server.models.events import AgentEvent
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.gate_scope import OutsideTheGateError, agent_code, gate_closed

logger = logging.getLogger(__name__)

_EVENT_LOG_MAX = 100


@dataclass
class AgentMessage:
    """A message from one agent to another."""

    from_agent: str
    to_agent: str
    query: str
    params: dict[str, object] = field(default_factory=dict)
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    tenant_id: str = ""  # Tenant scope — auto-filled on send


@dataclass
class AgentResponse:
    """Response to an agent query."""

    from_agent: str
    data: dict[str, object] = field(default_factory=dict)
    error: str | None = None


class AgentCoordinator:
    """In-process message bus for agent-to-agent communication.

    Supports two communication patterns:
    - Point-to-point: agent A sends a message to agent B and awaits a response.
    - Pub/sub: agents subscribe to event types and receive published events.

    MVP: Simple async queues.  Production: Redis Streams.
    """

    def __init__(self) -> None:
        self._handlers: dict[str, object] = {}  # agent_id -> handler callable
        self._message_log: list[AgentMessage] = []
        self._subscribers: dict[Enum, dict[str, Callable]] = defaultdict(dict)
        self._event_log: list[AgentEvent] = []

    # ---- Point-to-point messaging (existing) ----

    def register_handler(
        self,
        agent_id: str,
        handler: object,
    ) -> None:
        """Register a message handler for an agent."""
        self._handlers[agent_id] = handler

    def unregister_handler(self, agent_id: str) -> None:
        """Remove a registered message handler."""
        self._handlers.pop(agent_id, None)

    async def send(self, message: AgentMessage) -> AgentResponse:
        """Send a message to another agent and await response.

        Auto-fills ``message.tenant_id`` from the current context if not already set,
        so the message log can be filtered by tenant on read.
        """
        if not message.tenant_id:
            message.tenant_id = get_tenant_id()
        self._message_log.append(message)
        if len(self._message_log) > 200:
            self._message_log = self._message_log[-200:]
        handler = self._handlers.get(message.to_agent)
        if handler is None:
            return AgentResponse(
                from_agent=message.to_agent,
                error=f"Agent {message.to_agent} has no registered handler",
            )

        try:
            with gate_closed(), agent_code(message.to_agent):  # the receiving agent's own code
                if asyncio.iscoroutinefunction(handler):
                    result = await handler(message)
                else:
                    result = handler(message)  # type: ignore[operator]
            return AgentResponse(from_agent=message.to_agent, data=result or {})
        except OutsideTheGateError:
            raise  # a bug, never swallowed: raised only outside production (platform/gate_scope.py)
        except Exception as e:
            logger.exception("Error handling message to %s", message.to_agent)
            return AgentResponse(from_agent=message.to_agent, error=str(e))

    def recent_messages(self, tenant_id: str | None = None) -> list[AgentMessage]:
        """Return last 50 messages for the given tenant (defaults to current ContextVar)."""
        target = tenant_id if tenant_id is not None else get_tenant_id()
        filtered = [m for m in self._message_log if m.tenant_id == target]
        return filtered[-50:]

    # ---- Pub/sub event bus (new) ----

    def subscribe(self, agent_id: str, event_type: Enum, handler: Callable) -> None:
        """Subscribe an agent to a specific event type.

        If the agent already has a subscription for this event type, the handler
        is silently replaced (idempotent).
        """
        self._subscribers[event_type][agent_id] = handler
        logger.info(
            "Agent %s subscribed to %s (%d total subscribers)",
            agent_id,
            event_type.value,
            len(self._subscribers[event_type]),
        )

    def unsubscribe(self, agent_id: str, event_type: Enum) -> None:
        """Remove a subscription.

        No-op if the agent was not subscribed.
        """
        removed = self._subscribers[event_type].pop(agent_id, None)
        if removed is not None:
            logger.info(
                "Agent %s unsubscribed from %s (%d remaining)",
                agent_id,
                event_type.value,
                len(self._subscribers[event_type]),
            )

    async def publish_event(self, event: AgentEvent) -> int:
        """Publish an event to all subscribers. Returns number of handlers notified.

        Each subscriber handler is called asynchronously. If a handler raises an
        exception it is logged but does not prevent other handlers from running.

        Auto-fills ``event.tenant_id`` from the current context if not already set.
        """
        # Auto-fill tenant_id from ContextVar if empty
        if not event.tenant_id:
            event.tenant_id = get_tenant_id()

        # Append to event log, trimming to max size
        self._event_log.append(event)
        if len(self._event_log) > _EVENT_LOG_MAX:
            self._event_log = self._event_log[-_EVENT_LOG_MAX:]

        subscribers = self._subscribers.get(event.event_type, {})
        if not subscribers:
            logger.debug(
                "Event %s from %s published with no subscribers",
                event.event_type.value,
                event.source_agent,
            )
            return 0

        logger.info(
            "Publishing %s from %s to %d subscriber(s)",
            event.event_type.value,
            event.source_agent,
            len(subscribers),
        )

        notified = 0
        for agent_id, handler in subscribers.items():
            try:
                # The subscriber's own code, with the publisher's gate closed: what it does, and the tasks it
                # starts, go through its own gate (platform/gate_scope.py)
                with gate_closed(), agent_code(agent_id):
                    if asyncio.iscoroutinefunction(handler):
                        await handler(event)
                    else:
                        handler(event)  # type: ignore[operator]
                notified += 1
            except OutsideTheGateError:
                raise  # a bug, never swallowed: raised only outside production (platform/gate_scope.py)
            except Exception:
                logger.exception(
                    "Error in event handler for agent %s on %s",
                    agent_id,
                    event.event_type.value,
                )

        return notified

    def recent_events(self, tenant_id: str | None = None) -> list[AgentEvent]:
        """Return recent events for the given tenant (defaults to current ContextVar)."""
        target = tenant_id if tenant_id is not None else get_tenant_id()
        return [e for e in self._event_log if e.tenant_id == target]

    @property
    def subscriptions(self) -> dict[str, list[str]]:
        """Return a snapshot of current subscriptions: {event_type: [agent_ids]}."""
        return {
            event_type.value: list(agents.keys())
            for event_type, agents in self._subscribers.items()
        }


# Singleton
coordinator = AgentCoordinator()
