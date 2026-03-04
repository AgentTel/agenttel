"""Message bus — abstracts agent-to-agent and pub/sub communication."""

from app.platform.bus.base import MessageBus
from app.platform.bus.memory import InMemoryBus

__all__ = ["InMemoryBus", "MessageBus"]
