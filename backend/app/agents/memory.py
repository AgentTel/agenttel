"""Agent memory — persistent state per agent."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

MEMORY_DIR = Path("data/agent_memory")


class AgentMemory:
    """Persistent key-value memory for a single agent.

    MVP: JSON files on disk.  Production: database-backed.
    """

    def __init__(self, agent_id: str) -> None:
        self.agent_id = agent_id
        self._store: dict[str, object] = {}
        self._path = MEMORY_DIR / f"{agent_id}.json"
        self._lock = asyncio.Lock()

    async def load(self) -> None:
        if self._path.exists():
            content = await asyncio.to_thread(self._path.read_text)
            self._store = json.loads(content)
            logger.debug("Loaded memory for %s (%d keys)", self.agent_id, len(self._store))

    async def save(self) -> None:
        MEMORY_DIR.mkdir(parents=True, exist_ok=True)
        content = json.dumps(self._store, default=str, indent=2)
        await asyncio.to_thread(self._path.write_text, content)

    def get(self, key: str, default: object = None) -> object:
        val = self._store.get(key, default)
        # Return copies of mutable types to prevent concurrent modification
        if isinstance(val, (list, dict)):
            return copy.copy(val)  # shallow copy is sufficient
        return val

    async def set(self, key: str, value: object) -> None:
        async with self._lock:
            self._store[key] = value
            await self.save()

    async def append_to_list(self, key: str, value: object, max_items: int = 100) -> None:
        async with self._lock:
            lst = self._store.get(key, [])
            if not isinstance(lst, list):
                lst = []
            lst.append(value)
            if len(lst) > max_items:
                lst = lst[-max_items:]
            self._store[key] = lst
            await self.save()

    def items(self):
        """Return all key-value pairs (read-only view)."""
        return self._store.items()

    def keys_with_prefix(self, prefix: str) -> list[str]:
        """Return all keys starting with the given prefix."""
        return [k for k in self._store if k.startswith(prefix)]

    def set_sync(self, key: str, value: object) -> None:
        """Synchronous in-memory write (NOT persisted until save())."""
        self._store[key] = value

    @property
    def all_keys(self) -> list[str]:
        return list(self._store.keys())


def create_agent_memory(agent_id: str) -> AgentMemory:
    """Create the best available AgentMemory implementation.

    Returns a RedisAgentMemory when Redis is connected, otherwise falls back
    to the file-based AgentMemory.
    """
    from app.platform.redis_client import redis_client

    if redis_client.available:
        from app.agents.memory_redis import RedisAgentMemory

        return RedisAgentMemory(agent_id)
    return AgentMemory(agent_id)
