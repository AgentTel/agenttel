"""MessageBus interface — abstract base for agent communication.

Two implementations:
- InMemoryBus (memory.py): in-process async queues, for a single process.
- RedisBus (redis_bus.py): Redis Streams for publish/subscribe.

create_bus() (bus/__init__.py) returns a RedisBus when a Redis client is kept (REDIS_URL
set and usable, whether or not Redis answers yet) and an InMemoryBus otherwise.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


@dataclass
class BusMessage:
    """A message sent between agents via the bus."""

    from_agent: str
    to_agent: str
    topic: str
    payload: dict[str, object] = field(default_factory=dict)
    timestamp: datetime = field(default_factory=datetime.utcnow)


@dataclass
class BusResponse:
    """Response to a bus message."""

    from_agent: str
    data: dict[str, object] = field(default_factory=dict)
    error: str | None = None


# Handler type: async function that takes a BusMessage and returns a dict
HandlerFn = Callable[[BusMessage], Coroutine[Any, Any, dict[str, object]]]


class MessageBus(ABC):
    """Abstract message bus for agent communication.

    Supports two patterns:
      - Request/Response: send() — point-to-point, waits for reply
      - Publish/Subscribe: publish() / subscribe() — fan-out to topic subscribers
    """

    @abstractmethod
    def register_handler(self, agent_id: str, handler: HandlerFn) -> None:
        """Register a handler for direct messages to an agent."""

    @abstractmethod
    async def send(self, message: BusMessage) -> BusResponse:
        """Send a point-to-point message and await response."""

    @abstractmethod
    async def publish(self, topic: str, payload: dict[str, object], sender: str = "") -> None:
        """Publish an event to all subscribers of a topic."""

    @abstractmethod
    def subscribe(self, topic: str, handler: HandlerFn) -> None:
        """Subscribe to events on a topic."""

    @abstractmethod
    def recent_messages(self) -> list[BusMessage]:
        """Return recent message log for observability."""
