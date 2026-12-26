"""In-memory message bus — wraps the current AgentCoordinator pattern.

Used for development, testing, and single-process deployment.
Production deployments should use Redis Streams (redis.py).
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict

from agenttel_server.platform.bus.base import BusMessage, BusResponse, HandlerFn, MessageBus
from agenttel_server.platform.gate_scope import OutsideTheGateError, agent_code, gate_closed

logger = logging.getLogger(__name__)


class InMemoryBus(MessageBus):
    """In-process message bus backed by asyncio.

    Wraps the same semantics as AgentCoordinator but implements
    the MessageBus interface for swappable backends.
    """

    def __init__(self) -> None:
        self._handlers: dict[str, HandlerFn] = {}
        self._subscribers: dict[str, list[HandlerFn]] = defaultdict(list)
        self._message_log: list[BusMessage] = []

    def register_handler(self, agent_id: str, handler: HandlerFn) -> None:
        """Register a handler for direct messages to an agent."""
        self._handlers[agent_id] = handler

    async def send(self, message: BusMessage) -> BusResponse:
        """Send a point-to-point message and await response."""
        self._message_log.append(message)
        if len(self._message_log) > 200:
            self._message_log = self._message_log[-200:]
        handler = self._handlers.get(message.to_agent)
        if handler is None:
            return BusResponse(
                from_agent=message.to_agent,
                error=f"Agent {message.to_agent} has no registered handler",
            )

        try:
            with gate_closed(), agent_code(message.to_agent):  # the receiving agent's own code
                if asyncio.iscoroutinefunction(handler):
                    result = await handler(message)
                else:
                    result = handler(message)  # type: ignore[misc]
            return BusResponse(from_agent=message.to_agent, data=result or {})
        except OutsideTheGateError:
            raise  # a bug, never swallowed: raised only outside production (platform/gate_scope.py)
        except Exception as e:
            logger.exception("Error handling message to %s", message.to_agent)
            return BusResponse(from_agent=message.to_agent, error=str(e))

    async def publish(self, topic: str, payload: dict[str, object], sender: str = "") -> None:
        """Publish an event to all subscribers of a topic."""
        msg = BusMessage(from_agent=sender, to_agent="*", topic=topic, payload=payload)
        self._message_log.append(msg)
        if len(self._message_log) > 200:
            self._message_log = self._message_log[-200:]

        for handler in self._subscribers.get(topic, []):
            try:
                with gate_closed():  # a subscriber runs nothing through the publisher's gate
                    if asyncio.iscoroutinefunction(handler):
                        await handler(msg)
                    else:
                        handler(msg)  # type: ignore[misc]
            except OutsideTheGateError:
                raise
            except Exception as e:
                logger.exception("Error in subscriber for topic %s: %s", topic, e)

    def subscribe(self, topic: str, handler: HandlerFn) -> None:
        """Subscribe to events on a topic."""
        self._subscribers[topic].append(handler)

    def recent_messages(self) -> list[BusMessage]:
        """Return recent message log for observability."""
        return self._message_log[-50:]
