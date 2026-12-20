"""Redis-backed agent memory — per-tenant hashes and list keys.

Layout mirrors the file backend's per-tenant directory structure:

  scalars  → hash      ``agenttel:memory:{tenant_id}:{agent_id}``
  lists    → list key  ``agenttel:memory:{tenant_id}:{agent_id}:list:{key}``
  tracking → string    ``agenttel:memory:{tenant_id}:{agent_id}:__list_keys__``

Each tenant's data lives under its own Redis prefix, so deleting a tenant
is a single ``SCAN + DEL`` over ``agenttel:memory:{tenant_id}:*`` and
``HGETALL`` on a tenant's hash never returns another tenant's fields.
"""

from __future__ import annotations

import json
import logging

from agenttel_server.agents.memory import AgentMemory, _current_tenant

logger = logging.getLogger(__name__)

HASH_PREFIX = "agenttel:memory:"
LIST_INFIX = ":list:"
LIST_KEYS_SUFFIX = ":__list_keys__"


class RedisAgentMemory(AgentMemory):
    """Redis-backed agent memory with local cache, partitioned per tenant.

    Uses Redis hashes for scalar key-value pairs and Redis lists for
    list-typed values.  A local ``_stores`` dict (inherited from
    ``AgentMemory``) provides synchronous reads and is kept in sync with
    Redis on every write.
    """

    def __init__(self, agent_id: str) -> None:
        super().__init__(agent_id)
        # Per-tenant tracking of which keys are list-typed.
        self._list_keys_by_tenant: dict[str, set[str]] = {}

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _redis(self):
        """Return the raw redis client, or None if unavailable."""
        from agenttel_server.platform.redis_client import redis_client

        if redis_client.configured:
            return redis_client.client
        return None

    def _hash_key_for(self, tenant_id: str) -> str:
        return f"{HASH_PREFIX}{tenant_id}:{self.agent_id}"

    def _list_key_for(self, tenant_id: str, key: str) -> str:
        return f"{self._hash_key_for(tenant_id)}{LIST_INFIX}{key}"

    def _list_keys_tracking_key_for(self, tenant_id: str) -> str:
        return f"{self._hash_key_for(tenant_id)}{LIST_KEYS_SUFFIX}"

    def _list_keys_set_for(self, tenant_id: str) -> set[str]:
        return self._list_keys_by_tenant.setdefault(tenant_id, set())

    @staticmethod
    def _serialize(value: object) -> str:
        return json.dumps(value, default=str)

    @staticmethod
    def _deserialize(raw: str) -> object:
        try:
            return json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return raw

    # ------------------------------------------------------------------
    # Load / Save
    # ------------------------------------------------------------------

    async def load(self) -> None:
        """Load every tenant's data for this agent from Redis.

        Discovers tenants via ``SCAN agenttel:memory:*:{agent_id}``.
        Falls back to file-based load if Redis is unavailable.
        """
        rc = self._redis()
        if rc is None:
            await super().load()
            return

        try:
            pattern = f"{HASH_PREFIX}*:{self.agent_id}"
            tenant_ids: list[str] = []
            async for raw_key in rc.scan_iter(match=pattern):
                key = raw_key.decode() if isinstance(raw_key, bytes) else raw_key
                # Extract tenant_id from "agenttel:memory:{tenant_id}:{agent_id}"
                rest = key[len(HASH_PREFIX):]
                # Strip the trailing ":{agent_id}" — agent_id may itself contain
                # dashes but never colons, so rsplit on ':' is correct.
                tid, _, suffix = rest.rpartition(":")
                if suffix == self.agent_id and tid:
                    tenant_ids.append(tid)

            for tid in tenant_ids:
                await self._load_tenant_from_redis(rc, tid)

            logger.debug(
                "Loaded Redis memory for %s across %d tenants",
                self.agent_id, len(tenant_ids),
            )
        except Exception:
            logger.warning(
                "Failed to load memory from Redis for %s — falling back to file",
                self.agent_id,
                exc_info=True,
            )
            await super().load()

    async def _load_tenant_from_redis(self, rc, tenant_id: str) -> None:
        store = self._store_for(tenant_id)

        # Scalars
        raw_hash: dict = await rc.hgetall(self._hash_key_for(tenant_id))
        for k, v in raw_hash.items():
            field = k.decode() if isinstance(k, bytes) else k
            value = v.decode() if isinstance(v, bytes) else v
            store[field] = self._deserialize(value)

        # List-key tracking set
        list_keys_raw = await rc.get(self._list_keys_tracking_key_for(tenant_id))
        if list_keys_raw:
            raw = list_keys_raw.decode() if isinstance(list_keys_raw, bytes) else list_keys_raw
            self._list_keys_by_tenant[tenant_id] = set(json.loads(raw))

        # Lists
        for k in list(self._list_keys_set_for(tenant_id)):
            raw_items = await rc.lrange(self._list_key_for(tenant_id, k), 0, -1)
            if raw_items:
                store[k] = [
                    self._deserialize(item.decode() if isinstance(item, bytes) else item)
                    for item in raw_items
                ]

    async def save(self) -> None:
        """Write every currently-loaded tenant's store back to Redis."""
        rc = self._redis()
        if rc is None:
            await super().save()
            return

        try:
            for tid in list(self._stores.keys()):
                await self._save_tenant_to_redis(rc, tid)
        except Exception:
            logger.warning(
                "Failed to save memory to Redis for %s — falling back to file",
                self.agent_id,
                exc_info=True,
            )
            await super().save()

    async def _save_tenant_to_redis(self, rc, tenant_id: str) -> None:
        store = self._stores[tenant_id]
        scalars: dict[str, str] = {}
        list_keys: set[str] = set()

        for k, v in store.items():
            if isinstance(v, list):
                list_keys.add(k)
            else:
                scalars[k] = self._serialize(v)

        if scalars:
            await rc.hset(self._hash_key_for(tenant_id), mapping=scalars)

        pipe = rc.pipeline()
        for k in list_keys:
            lk = self._list_key_for(tenant_id, k)
            pipe.delete(lk)
            items = store[k]
            if items:
                pipe.rpush(lk, *[self._serialize(item) for item in items])
        await pipe.execute()

        self._list_keys_by_tenant[tenant_id] = list_keys
        await rc.set(
            self._list_keys_tracking_key_for(tenant_id),
            json.dumps(list(list_keys)),
        )

    # ------------------------------------------------------------------
    # Key-value operations — write-through to Redis on every mutation
    # ------------------------------------------------------------------

    async def set(self, key: str, value: object) -> None:
        writes = self._dry_run_writes()
        if writes is not None:
            writes[key] = value
            return
        tid = _current_tenant()
        async with self._lock_for(tid):
            self._store_for(tid)[key] = value

            rc = self._redis()
            if rc is None:
                # No Redis — fall back to file-based persistence for this tenant.
                await self._save_tenant(tid)
                return

            try:
                if isinstance(value, list):
                    lk = self._list_key_for(tid, key)
                    pipe = rc.pipeline()
                    pipe.delete(lk)
                    if value:
                        pipe.rpush(lk, *[self._serialize(item) for item in value])
                    await pipe.execute()

                    list_set = self._list_keys_set_for(tid)
                    list_set.add(key)
                    await rc.set(
                        self._list_keys_tracking_key_for(tid),
                        json.dumps(list(list_set)),
                    )
                else:
                    await rc.hset(
                        self._hash_key_for(tid), key, self._serialize(value),
                    )
            except Exception:
                logger.warning(
                    "Failed to write key '%s' to Redis for %s/%s",
                    key, tid, self.agent_id, exc_info=True,
                )

    async def append_to_list(
        self, key: str, value: object, max_items: int = 100,
    ) -> None:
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

            rc = self._redis()
            if rc is None:
                await self._save_tenant(tid)
                return

            try:
                lk = self._list_key_for(tid, key)
                pipe = rc.pipeline()
                pipe.rpush(lk, self._serialize(value))
                pipe.ltrim(lk, -max_items, -1)
                await pipe.execute()

                list_set = self._list_keys_set_for(tid)
                if key not in list_set:
                    list_set.add(key)
                    await rc.set(
                        self._list_keys_tracking_key_for(tid),
                        json.dumps(list(list_set)),
                    )
            except Exception:
                logger.warning(
                    "Failed to append to list '%s' in Redis for %s/%s",
                    key, tid, self.agent_id, exc_info=True,
                )
