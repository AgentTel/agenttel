"""Message bus — abstracts agent-to-agent and pub/sub communication."""

from app.platform.bus.base import MessageBus
from app.platform.bus.memory import InMemoryBus

__all__ = ["InMemoryBus", "MessageBus", "create_bus"]


def create_bus() -> MessageBus:
    """Create the best available MessageBus implementation.

    Returns a RedisBus when Redis is connected, otherwise falls back
    to InMemoryBus for single-process operation.
    """
    from app.platform.redis_client import redis_client

    if redis_client.available:
        from app.platform.bus.redis_bus import RedisBus

        return RedisBus()
    return InMemoryBus()
