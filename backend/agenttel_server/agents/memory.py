"""Agent memory — per-tenant persistent state.

Layout: ``data/agent_memory/{tenant_id}/{agent_id}.json`` — one file per
``(tenant, agent)`` pair, bare keys inside.  The tenant boundary is the
filesystem boundary, which makes tenant deletion (``rm -rf``), backup,
export, quota, and per-tenant encryption-at-rest natural FS operations.

Each public method reads ``get_tenant_id()`` from the request/loop context
and operates on that tenant's per-tenant store only.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

MEMORY_DIR = Path("data/agent_memory")


def _current_tenant() -> str:
    from agenttel_server.platform.context import get_tenant_id

    return get_tenant_id()


class AgentMemory:
    """Persistent key-value memory for a single agent, partitioned per tenant.

    MVP: JSON files on disk.  Production: database-backed.
    """

    def __init__(self, agent_id: str) -> None:
        self.agent_id = agent_id
        # Per-tenant in-memory stores. A tenant's entry is created lazily on
        # first read or write under that tenant's context.
        self._stores: dict[str, dict[str, object]] = {}
        # Per-tenant locks so writes for tenant A never block tenant B's writes.
        self._locks: dict[str, asyncio.Lock] = {}

    # ------------------------------------------------------------------
    # Path / store / lock helpers
    # ------------------------------------------------------------------

    def _path_for(self, tenant_id: str) -> Path:
        return MEMORY_DIR / tenant_id / f"{self.agent_id}.json"

    def _store_for(self, tenant_id: str) -> dict[str, object]:
        return self._stores.setdefault(tenant_id, {})

    def _lock_for(self, tenant_id: str) -> asyncio.Lock:
        lock = self._locks.get(tenant_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[tenant_id] = lock
        return lock

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    async def load(self) -> None:
        """Eagerly load every tenant's file for this agent.

        Walks ``data/agent_memory/*/`` looking for ``{agent_id}.json``.
        Production code never calls this — agents accumulate state lazily
        via writes during cycles.  Tests use it to simulate a restart.
        """
        if not MEMORY_DIR.exists():
            return

        for tenant_dir in await asyncio.to_thread(_list_subdirs, MEMORY_DIR):
            path = tenant_dir / f"{self.agent_id}.json"
            if not path.exists():
                continue
            content = await asyncio.to_thread(path.read_text)
            self._stores[tenant_dir.name] = json.loads(content)
            logger.debug(
                "Loaded memory for %s/%s (%d keys)",
                tenant_dir.name, self.agent_id, len(self._stores[tenant_dir.name]),
            )

    async def save(self) -> None:
        """Persist every currently-loaded tenant's store to disk."""
        for tenant_id in list(self._stores.keys()):
            await self._save_tenant(tenant_id)

    async def _save_tenant(self, tenant_id: str) -> None:
        path = self._path_for(tenant_id)
        await asyncio.to_thread(path.parent.mkdir, parents=True, exist_ok=True)
        content = json.dumps(self._stores[tenant_id], default=str, indent=2)
        await asyncio.to_thread(path.write_text, content)

    # ------------------------------------------------------------------
    # Tenant-scoped key-value API (each method operates on the calling
    # request/loop's current tenant, resolved from the ContextVar).
    # ------------------------------------------------------------------

    def get(self, key: str, default: object = None) -> object:
        store = self._stores.get(_current_tenant())
        if store is None:
            return default
        val = store.get(key, default)
        # Return copies of mutable types to prevent concurrent modification
        if isinstance(val, (list, dict)):
            return copy.copy(val)
        return val

    async def set(self, key: str, value: object) -> None:
        tid = _current_tenant()
        async with self._lock_for(tid):
            self._store_for(tid)[key] = value
            await self._save_tenant(tid)

    async def append_to_list(
        self, key: str, value: object, max_items: int = 100,
    ) -> None:
        tid = _current_tenant()
        async with self._lock_for(tid):
            store = self._store_for(tid)
            lst = store.get(key, [])
            if not isinstance(lst, list):
                lst = []
            lst.append(value)
            if len(lst) > max_items:
                lst = lst[-max_items:]
            store[key] = lst
            await self._save_tenant(tid)

    def items(self):
        """Return current-tenant ``(key, value)`` pairs."""
        return list(self._stores.get(_current_tenant(), {}).items())

    def keys_with_prefix(self, prefix: str) -> list[str]:
        """Return current-tenant keys starting with the given prefix."""
        return [
            k
            for k in self._stores.get(_current_tenant(), {})
            if k.startswith(prefix)
        ]

    def set_sync(self, key: str, value: object) -> None:
        """Synchronous in-memory write (NOT persisted until save())."""
        self._store_for(_current_tenant())[key] = value

    @property
    def all_keys(self) -> list[str]:
        return list(self._stores.get(_current_tenant(), {}).keys())


def _list_subdirs(path: Path) -> list[Path]:
    """List immediate subdirectories of ``path`` (sync, runs in thread)."""
    return [p for p in path.iterdir() if p.is_dir()]


def create_agent_memory(agent_id: str) -> AgentMemory:
    """Create the best available AgentMemory implementation.

    Returns a RedisAgentMemory when Redis is connected, otherwise falls back
    to the file-based AgentMemory.
    """
    from agenttel_server.platform.redis_client import redis_client

    if redis_client.available:
        from agenttel_server.agents.memory_redis import RedisAgentMemory

        return RedisAgentMemory(agent_id)
    return AgentMemory(agent_id)
