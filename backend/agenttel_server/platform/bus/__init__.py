"""Message bus — abstracts agent-to-agent and pub/sub communication."""

from agenttel_server.platform.bus.base import MessageBus
from agenttel_server.platform.bus.memory import InMemoryBus

__all__ = ["InMemoryBus", "MessageBus", "create_bus"]


def create_bus() -> MessageBus:
    """Create the best available MessageBus implementation.

    Returns a RedisBus when a Redis client is kept (REDIS_URL is set and usable,
    whether or not Redis answers yet), otherwise falls back to InMemoryBus for
    single-process operation.
    """
    from agenttel_server.platform.redis_client import redis_client

    if redis_client.configured:
        from agenttel_server.platform.bus.redis_bus import RedisBus

        return RedisBus()
    return InMemoryBus()
