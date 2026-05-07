"""Agent memory — persistent state per agent, tenant-scoped at the access layer.

Each public method reads ``get_tenant_id()`` from the request/loop context and
namespaces keys as ``"{tenant_id}::{key}"`` inside the underlying store.
Two tenants writing the same logical key (e.g. ``"active_alerts"``) never
collide and never see each other's values.

Legacy un-namespaced keys persisted before this scoping was introduced are
quarantined into the ``__legacy__`` namespace on load.  No real tenant ever
has that id, so the data becomes invisible without being deleted.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

MEMORY_DIR = Path("data/agent_memory")

# Separator inside the underlying store between tenant_id and the user-visible
# key.  ``::`` is unambiguous: tenant_ids are validated to alphanumerics + dash
# at the auth layer, and user keys never contain ``::``.
_TENANT_SEP = "::"

# Quarantine namespace for un-namespaced keys discovered on load.  No real
# tenant ever uses this id, so quarantined data is invisible while remaining
# recoverable from the underlying file/hash if needed for forensics.
_LEGACY_TENANT = "__legacy__"


def _current_tenant() -> str:
    from app.platform.context import get_tenant_id

    return get_tenant_id()


class AgentMemory:
    """Persistent key-value memory for a single agent, scoped per tenant.

    MVP: JSON files on disk.  Production: database-backed.
    """

    def __init__(self, agent_id: str) -> None:
        self.agent_id = agent_id
        # Internal layout: keys are stored as ``"{tenant_id}::{key}"``.
        self._store: dict[str, object] = {}
        self._path = MEMORY_DIR / f"{agent_id}.json"
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # Tenant-namespacing helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _scoped(tenant_id: str, key: str) -> str:
        return f"{tenant_id}{_TENANT_SEP}{key}"

    @staticmethod
    def _scoped_prefix(tenant_id: str) -> str:
        return f"{tenant_id}{_TENANT_SEP}"

    def _migrate_legacy_in_place(self) -> None:
        """Promote any un-namespaced keys in ``_store`` to the legacy namespace.

        Idempotent — safe to call repeatedly.
        """
        moved = 0
        for k in list(self._store.keys()):
            if _TENANT_SEP not in k:
                self._store[self._scoped(_LEGACY_TENANT, k)] = self._store.pop(k)
                moved += 1
        if moved:
            logger.warning(
                "Agent %s: quarantined %d legacy un-namespaced memory key(s) "
                "into '%s' tenant",
                self.agent_id, moved, _LEGACY_TENANT,
            )

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    async def load(self) -> None:
        if self._path.exists():
            content = await asyncio.to_thread(self._path.read_text)
            self._store = json.loads(content)
            self._migrate_legacy_in_place()
            logger.debug(
                "Loaded memory for %s (%d keys)", self.agent_id, len(self._store),
            )

    async def save(self) -> None:
        MEMORY_DIR.mkdir(parents=True, exist_ok=True)
        content = json.dumps(self._store, default=str, indent=2)
        await asyncio.to_thread(self._path.write_text, content)

    # ------------------------------------------------------------------
    # Tenant-scoped key-value API
    # ------------------------------------------------------------------

    def get(self, key: str, default: object = None) -> object:
        scoped = self._scoped(_current_tenant(), key)
        val = self._store.get(scoped, default)
        # Return copies of mutable types to prevent concurrent modification
        if isinstance(val, (list, dict)):
            return copy.copy(val)
        return val

    async def set(self, key: str, value: object) -> None:
        async with self._lock:
            self._store[self._scoped(_current_tenant(), key)] = value
            await self.save()

    async def append_to_list(
        self, key: str, value: object, max_items: int = 100,
    ) -> None:
        async with self._lock:
            scoped = self._scoped(_current_tenant(), key)
            lst = self._store.get(scoped, [])
            if not isinstance(lst, list):
                lst = []
            lst.append(value)
            if len(lst) > max_items:
                lst = lst[-max_items:]
            self._store[scoped] = lst
            await self.save()

    def items(self):
        """Return current-tenant ``(key, value)`` pairs with tenant prefix stripped."""
        prefix = self._scoped_prefix(_current_tenant())
        return [
            (k[len(prefix):], v)
            for k, v in self._store.items()
            if k.startswith(prefix)
        ]

    def keys_with_prefix(self, prefix: str) -> list[str]:
        """Return current-tenant keys starting with the given key-prefix."""
        tenant_prefix = self._scoped_prefix(_current_tenant())
        full_prefix = tenant_prefix + prefix
        return [
            k[len(tenant_prefix):]
            for k in self._store
            if k.startswith(full_prefix)
        ]

    def set_sync(self, key: str, value: object) -> None:
        """Synchronous in-memory write (NOT persisted until save())."""
        self._store[self._scoped(_current_tenant(), key)] = value

    @property
    def all_keys(self) -> list[str]:
        prefix = self._scoped_prefix(_current_tenant())
        return [
            k[len(prefix):]
            for k in self._store
            if k.startswith(prefix)
        ]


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
