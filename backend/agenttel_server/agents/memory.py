"""Agent memory — per-tenant persistent state, stored in Postgres.

    agent code ── get(key) ──────────────▶ in-process copy of the tenant's keys
               ── set / append_to_list ──▶ in-process copy + upsert into agent_memory
    startup ───── import_legacy_files() ─▶ old data/agent_memory/*.json, once
    startup ───── load() ────────────────▶ every tenant's keys for the agent
    a cycle ───── reload_prefix(prefix) ─▶ keys another process saves, read again
    dry run ───── set / append_to_list ──▶ the run only (read back by the run, then dropped)

One row per (tenant, agent, key) in ``agent_memory``. ``get`` stays sync, so
it reads the in-process copy: agents load all tenants at startup, and every
async call loads the current tenant first if it hasn't been. Writes go
through to the database, so memory survives restarts and is in backups.

Each public method reads ``get_tenant_id()`` from the request/loop context
and operates on that tenant's keys only.

API routes and tools don't construct their own ``AgentMemory``: they use
``memory_for(agent_id)``, the registered agent's memory loaded for the
caller's tenant.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
from pathlib import Path

from agenttel_server.platform.context import dry_run_writes

logger = logging.getLogger(__name__)

# Where agents kept memory before it moved to the database; read once by
# import_legacy_files().
MEMORY_DIR = Path("data/agent_memory")


def _current_tenant() -> str:
    from agenttel_server.platform.context import get_tenant_id

    return get_tenant_id()


def _storage():
    from agenttel_server.data.storage import storage

    return storage


class AgentMemory:
    """Persistent key-value memory for a single agent, partitioned per tenant."""

    def __init__(self, agent_id: str) -> None:
        self.agent_id = agent_id
        # Per-tenant in-process copies of the stored keys.
        self._stores: dict[str, dict[str, object]] = {}
        # Tenants whose keys have been read from the database in this process.
        self._loaded: set[str] = set()
        # Keys written with set_sync and not yet saved, per tenant.
        self._dirty: dict[str, set[str]] = {}
        # The keys each save() under way is writing: (tenant, keys).
        self._saving: list[tuple[str, set[str]]] = []
        # Per-tenant locks so writes for tenant A never block tenant B's writes.
        self._locks: dict[str, asyncio.Lock] = {}

    def _store_for(self, tenant_id: str) -> dict[str, object]:
        return self._stores.setdefault(tenant_id, {})

    def _dry_run_writes(self) -> dict[str, object] | None:
        """What this agent wrote in the dry run under way, or None outside one."""
        return dry_run_writes(self.agent_id, _current_tenant())

    def _append_in_dry_run(self, key: str, value: object, max_items: int) -> bool:
        """``append_to_list`` in a dry run: False outside one."""
        writes = self._dry_run_writes()
        if writes is None:
            return False
        current = self.get(key, [])
        writes[key] = [*(current if isinstance(current, list) else []), value][-max_items:]
        return True

    def _lock_for(self, tenant_id: str) -> asyncio.Lock:
        lock = self._locks.get(tenant_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[tenant_id] = lock
        return lock

    # ------------------------------------------------------------------
    # Loading and saving
    # ------------------------------------------------------------------

    async def load(self) -> None:
        """Read every tenant's keys for this agent (startup, or to simulate one)."""
        stored = await _storage().load_agent_memory(self.agent_id)
        self._stores = stored
        self._loaded = set(stored)
        self._dirty = {}
        logger.debug("Loaded memory for %s (%d tenants)", self.agent_id, len(stored))

    async def ensure_loaded(self) -> None:
        """Read the current tenant's keys if this process hasn't yet."""
        tid = _current_tenant()
        if tid in self._loaded:
            return
        async with self._lock_for(tid):
            if tid in self._loaded:
                return
            stored = await _storage().load_agent_memory(self.agent_id, tenant_id=tid)
            # Keys written before the load (set_sync) win over stored ones.
            self._stores[tid] = {**stored.get(tid, {}), **self._stores.get(tid, {})}
            self._loaded.add(tid)

    async def reload_prefix(self, prefix: str) -> None:
        """Read the current tenant's keys starting with ``prefix`` again, for keys another process saves
        (an api process, say, saving what a worker's agent reads): this process's copy of each takes the
        stored value. Keys written with ``set_sync`` and not saved yet, or being saved, stay as written."""
        await self.ensure_loaded()
        tid = _current_tenant()
        async with self._lock_for(tid):
            unsaved = self._unsaved(tid)
            stored = await _storage().load_agent_memory_prefix(self.agent_id, tid, prefix)
            unsaved |= self._unsaved(tid)  # before and after: a save can finish, or a key be marked, during the read
            self._store_for(tid).update({k: v for k, v in stored.items() if k not in unsaved})

    def _unsaved(self, tenant_id: str) -> set[str]:
        """The tenant's keys marked with ``set_sync``, and those a save() is writing."""
        return self._dirty.get(tenant_id, set()).union(*(keys for t, keys in self._saving if t == tenant_id))

    async def save(self) -> None:
        """Write keys changed with ``set_sync`` (other writes are already saved).

        A key changed while its tenant's write is under way is written by the next ``save()``,
        and so are the keys of a write that fails.
        """
        for tenant_id in list(self._dirty):
            # Taken before the write, so a key marked while it waits isn't cleared with the ones it wrote.
            keys = self._dirty.pop(tenant_id, set())
            store = self._stores.get(tenant_id, {})
            items = {k: store[k] for k in keys if k in store}
            if not items:
                continue
            saving = (tenant_id, keys)
            self._saving.append(saving)
            try:
                await _storage().save_agent_memory(tenant_id, self.agent_id, items)
            except BaseException:  # a cancelled save too
                self._dirty.setdefault(tenant_id, set()).update(keys)
                raise
            finally:
                self._saving.remove(saving)

    # ------------------------------------------------------------------
    # Tenant-scoped key-value API (each method operates on the calling
    # request/loop's current tenant, resolved from the ContextVar).
    # ------------------------------------------------------------------

    def get(self, key: str, default: object = None) -> object:
        writes = self._dry_run_writes()
        if writes is not None and key in writes:
            val = writes[key]
        else:
            store = self._stores.get(_current_tenant())
            if store is None:
                return default
            val = store.get(key, default)
        # Return copies of mutable types to prevent concurrent modification
        if isinstance(val, (list, dict)):
            return copy.copy(val)
        return val

    async def aget(self, key: str, default: object = None) -> object:
        """``get`` after making sure the current tenant is loaded (for API paths)."""
        await self.ensure_loaded()
        return self.get(key, default)

    async def set(self, key: str, value: object) -> None:
        await self.ensure_loaded()
        writes = self._dry_run_writes()
        if writes is not None:
            writes[key] = value
            return
        tid = _current_tenant()
        async with self._lock_for(tid):
            self._store_for(tid)[key] = value
            await _storage().save_agent_memory(tid, self.agent_id, {key: value})

    async def append_to_list(
        self, key: str, value: object, max_items: int = 100,
    ) -> None:
        await self.ensure_loaded()
        if self._append_in_dry_run(key, value, max_items):
            return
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
            await _storage().save_agent_memory(tid, self.agent_id, {key: lst})

    def items(self):
        """Return current-tenant ``(key, value)`` pairs."""
        return list(self._visible().items())

    def keys_with_prefix(self, prefix: str) -> list[str]:
        """Return current-tenant keys starting with the given prefix."""
        return [k for k in self._visible() if k.startswith(prefix)]

    def set_sync(self, key: str, value: object) -> None:
        """Synchronous in-process write, saved by the next ``save()``."""
        writes = self._dry_run_writes()
        if writes is not None:
            writes[key] = value
            return
        tid = _current_tenant()
        self._store_for(tid)[key] = value
        self._dirty.setdefault(tid, set()).add(key)

    @property
    def all_keys(self) -> list[str]:
        return list(self._visible())

    def _visible(self) -> dict[str, object]:
        """The current tenant's keys, as a dry run under way sees them."""
        return {**self._stores.get(_current_tenant(), {}), **(self._dry_run_writes() or {})}


async def memory_for(agent_id: str) -> AgentMemory:
    """The registered agent's memory, loaded for the caller's tenant.

    API routes and tools use this rather than constructing an AgentMemory, so
    they read what the agent wrote. An agent that isn't registered gets a
    fresh instance over the same rows.
    """
    from agenttel_server.agents.registry import agent_registry

    memory = getattr(agent_registry.get(agent_id), "memory", None)
    if memory is None:
        memory = AgentMemory(agent_id)
    if hasattr(memory, "ensure_loaded"):
        await memory.ensure_loaded()
    return memory


async def load_registered_memories(memory_dir: Path | None = None) -> None:
    """Startup: import the old memory files once, then read every registered
    agent's keys for all tenants, so sync ``get`` sees them from the first run."""
    from agenttel_server.agents.registry import agent_registry

    await import_legacy_files(memory_dir)
    for info in agent_registry.list_all():
        memory = getattr(agent_registry.get(info.id), "memory", None)
        if isinstance(memory, AgentMemory):
            await memory.load()


async def import_legacy_files(memory_dir: Path | None = None) -> int:
    """Copy memory from the old JSON files into the database, once.

    ``{memory_dir}/{tenant}/{agent}.json`` files are imported without
    overwriting keys already in the table, then renamed ``*.json.imported``.
    Runs at startup under an advisory lock, so workers starting together
    import each file once. Returns the number of keys imported.
    """
    memory_dir = memory_dir or MEMORY_DIR
    if not await asyncio.to_thread(memory_dir.exists):
        return 0
    storage = _storage()
    imported = 0
    async with storage.agent_memory_import_lock():
        for path in await asyncio.to_thread(lambda: sorted(memory_dir.glob("*/*.json"))):
            tenant_id, agent_id = path.parent.name, path.stem
            try:
                items = json.loads(await asyncio.to_thread(path.read_text))
            except (OSError, ValueError):
                logger.warning("Skipping unreadable agent memory file %s", path)
                continue
            if isinstance(items, dict) and items:
                imported += await storage.import_agent_memory(tenant_id, agent_id, items)
            await asyncio.to_thread(path.rename, path.with_name(path.name + ".imported"))
    if imported:
        logger.info("Imported %d agent memory keys from %s", imported, memory_dir)
    return imported


def create_agent_memory(agent_id: str) -> AgentMemory:
    """Create the best available AgentMemory implementation.

    Returns a RedisAgentMemory when a Redis client is kept (REDIS_URL set and
    usable, whether or not Redis answers yet), otherwise the Postgres-backed
    AgentMemory.
    """
    from agenttel_server.platform.redis_client import redis_client

    if redis_client.configured:
        from agenttel_server.agents.memory_redis import RedisAgentMemory

        return RedisAgentMemory(agent_id)
    return AgentMemory(agent_id)
