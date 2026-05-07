"""Redis-backed agent memory — persistent state per agent using Redis hashes.

Stores key-value pairs in Redis hashes and list values in Redis lists.
Maintains a local cache for synchronous reads.  Falls back gracefully
when Redis is unavailable.

All keys are tenant-namespaced (``"{tenant_id}::{key}"``) by the parent
``AgentMemory`` API.  This module is responsible for round-tripping those
namespaced keys to/from Redis verbatim — Redis is binary-safe so the ``::``
separator is preserved end-to-end.
"""

from __future__ import annotations

import json
import logging

from app.agents.memory import (
    _LEGACY_TENANT,
    _TENANT_SEP,
    AgentMemory,
    _current_tenant,
)

logger = logging.getLogger(__name__)

# Key namespace
HASH_PREFIX = "agenttel:memory:"
LIST_INFIX = ":list:"


class RedisAgentMemory(AgentMemory):
    """Redis-backed agent memory with local cache.

    Uses Redis hashes for scalar key-value pairs and Redis lists for
    list-typed values.  A local ``_store`` dict provides synchronous
    access and is kept in sync with Redis on every write.

    Falls back to the parent ``AgentMemory`` (JSON file) behaviour if
    Redis becomes unavailable mid-operation.
    """

    def __init__(self, agent_id: str) -> None:
        super().__init__(agent_id)
        self._hash_key = f"{HASH_PREFIX}{agent_id}"
        self._list_keys_set: set[str] = set()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _redis(self):
        """Return the raw redis client, or None."""
        from app.platform.redis_client import redis_client

        if redis_client.available:
            return redis_client.client
        return None

    def _list_key(self, scoped_key: str) -> str:
        """Redis key for a list value, given a tenant-namespaced key."""
        return f"{HASH_PREFIX}{self.agent_id}{LIST_INFIX}{scoped_key}"

    @staticmethod
    def _serialize(value: object) -> str:
        """JSON-serialize a value for storage in Redis."""
        return json.dumps(value, default=str)

    @staticmethod
    def _deserialize(raw: str) -> object:
        """Deserialize a JSON string from Redis."""
        try:
            return json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return raw

    def _migrate_list_keys_set(self) -> None:
        """Quarantine list-keys that lack a tenant namespace."""
        migrated: set[str] = set()
        for k in self._list_keys_set:
            if _TENANT_SEP in k:
                migrated.add(k)
            else:
                migrated.add(self._scoped(_LEGACY_TENANT, k))
        self._list_keys_set = migrated

    # ------------------------------------------------------------------
    # Load / Save
    # ------------------------------------------------------------------

    async def load(self) -> None:
        """Load all keys from Redis into the local cache.

        Falls back to parent (file-based) load if Redis is unavailable.
        Quarantines any pre-existing un-namespaced keys.
        """
        rc = self._redis()
        if rc is None:
            await super().load()
            return

        try:
            # Load hash (scalar values)
            raw_hash: dict[str, str] = await rc.hgetall(self._hash_key)
            for k, v in raw_hash.items():
                self._store[k] = self._deserialize(v)

            # Load list keys tracking set
            list_keys_raw = await rc.get(f"{self._hash_key}:__list_keys__")
            if list_keys_raw:
                self._list_keys_set = set(json.loads(list_keys_raw))

            # Load lists (lookup by their stored — possibly legacy — key)
            for k in list(self._list_keys_set):
                raw_items = await rc.lrange(self._list_key(k), 0, -1)
                if raw_items:
                    self._store[k] = [self._deserialize(item) for item in raw_items]

            # Quarantine legacy un-namespaced keys.  Affects both _store
            # (scalars + lists) and _list_keys_set in lockstep.
            self._migrate_legacy_in_place()
            self._migrate_list_keys_set()

            logger.debug(
                "Loaded Redis memory for %s (%d keys)", self.agent_id, len(self._store),
            )
        except Exception:
            logger.warning(
                "Failed to load memory from Redis for %s — falling back to file",
                self.agent_id,
                exc_info=True,
            )
            await super().load()

    async def save(self) -> None:
        """Write entire local cache to Redis.

        Falls back to parent (file-based) save if Redis is unavailable.
        """
        rc = self._redis()
        if rc is None:
            await super().save()
            return

        try:
            # Separate scalars and lists
            scalars: dict[str, str] = {}
            list_keys: set[str] = set()

            for k, v in self._store.items():
                if isinstance(v, list):
                    list_keys.add(k)
                else:
                    scalars[k] = self._serialize(v)

            # Write scalars as hash
            if scalars:
                await rc.hset(self._hash_key, mapping=scalars)

            # Write lists
            pipe = rc.pipeline()
            for k in list_keys:
                lk = self._list_key(k)
                pipe.delete(lk)
                items = self._store[k]
                if items:
                    pipe.rpush(lk, *[self._serialize(item) for item in items])
            # Track list keys
            self._list_keys_set = list_keys
            await pipe.execute()

            # Persist list keys set
            await rc.set(
                f"{self._hash_key}:__list_keys__",
                json.dumps(list(list_keys)),
            )

            logger.debug(
                "Saved Redis memory for %s (%d keys)", self.agent_id, len(self._store),
            )
        except Exception:
            logger.warning(
                "Failed to save memory to Redis for %s — falling back to file",
                self.agent_id,
                exc_info=True,
            )
            await super().save()

    # ------------------------------------------------------------------
    # Key-value operations
    # ------------------------------------------------------------------

    async def set(self, key: str, value: object) -> None:
        """Write a tenant-scoped key to both local cache and Redis."""
        async with self._lock:
            scoped = self._scoped(_current_tenant(), key)
            self._store[scoped] = value

            rc = self._redis()
            if rc is not None:
                try:
                    if isinstance(value, list):
                        lk = self._list_key(scoped)
                        pipe = rc.pipeline()
                        pipe.delete(lk)
                        if value:
                            pipe.rpush(lk, *[self._serialize(item) for item in value])
                        await pipe.execute()

                        self._list_keys_set.add(scoped)
                        await rc.set(
                            f"{self._hash_key}:__list_keys__",
                            json.dumps(list(self._list_keys_set)),
                        )
                    else:
                        await rc.hset(self._hash_key, scoped, self._serialize(value))
                except Exception:
                    logger.warning(
                        "Failed to write key '%s' to Redis for %s",
                        scoped,
                        self.agent_id,
                        exc_info=True,
                    )

    async def append_to_list(
        self, key: str, value: object, max_items: int = 100,
    ) -> None:
        """Append to a tenant-scoped list in both local cache and Redis.

        Uses RPUSH + LTRIM in Redis for atomic bounded append.
        """
        async with self._lock:
            scoped = self._scoped(_current_tenant(), key)

            # Update local cache
            lst = self._store.get(scoped, [])
            if not isinstance(lst, list):
                lst = []
            lst.append(value)
            if len(lst) > max_items:
                lst = lst[-max_items:]
            self._store[scoped] = lst

            rc = self._redis()
            if rc is not None:
                try:
                    lk = self._list_key(scoped)
                    pipe = rc.pipeline()
                    pipe.rpush(lk, self._serialize(value))
                    pipe.ltrim(lk, -max_items, -1)
                    await pipe.execute()

                    if scoped not in self._list_keys_set:
                        self._list_keys_set.add(scoped)
                        await rc.set(
                            f"{self._hash_key}:__list_keys__",
                            json.dumps(list(self._list_keys_set)),
                        )
                except Exception:
                    logger.warning(
                        "Failed to append to list '%s' in Redis for %s",
                        scoped,
                        self.agent_id,
                        exc_info=True,
                    )
