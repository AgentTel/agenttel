"""General-purpose cache backed by Redis with TTL support.

All operations degrade gracefully when Redis is unavailable — get() returns
None, set()/delete() are no-ops, and incr() returns 0.
"""

from __future__ import annotations

import json
import logging

logger = logging.getLogger(__name__)

# Key namespace
KEY_PREFIX = "agenttel:cache:"


class Cache:
    """Redis-backed cache with JSON serialization and TTL.

    Usage::

        cache = Cache()
        await cache.set("my_key", {"data": 42}, ttl=600)
        val = await cache.get("my_key")  # {"data": 42}
        await cache.delete("my_key")
    """

    def _redis(self):
        """Return the raw redis client, or None."""
        from agenttel_server.platform.redis_client import redis_client

        if redis_client.configured:
            return redis_client.client
        return None

    def _full_key(self, key: str) -> str:
        """Return the namespaced Redis key."""
        return f"{KEY_PREFIX}{key}"

    async def get(self, key: str) -> object | None:
        """Get a cached value by key.

        Returns None if the key does not exist or Redis is unavailable.
        """
        rc = self._redis()
        if rc is None:
            return None

        try:
            raw = await rc.get(self._full_key(key))
            if raw is None:
                return None
            return json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return raw
        except Exception:
            logger.warning("Cache get failed for key '%s'", key, exc_info=True)
            return None

    async def set(self, key: str, value: object, ttl: int = 300) -> None:
        """Set a cached value with TTL (in seconds, default 5 minutes).

        No-op when Redis is unavailable.
        """
        rc = self._redis()
        if rc is None:
            return

        try:
            serialized = json.dumps(value, default=str)
            await rc.set(self._full_key(key), serialized, ex=ttl)
        except Exception:
            logger.warning("Cache set failed for key '%s'", key, exc_info=True)

    async def delete(self, key: str) -> None:
        """Delete a cached key.

        No-op when Redis is unavailable.
        """
        rc = self._redis()
        if rc is None:
            return

        try:
            await rc.delete(self._full_key(key))
        except Exception:
            logger.warning("Cache delete failed for key '%s'", key, exc_info=True)

    async def incr(self, key: str) -> int:
        """Increment a counter and return the new value.

        Returns 0 when Redis is unavailable.
        """
        rc = self._redis()
        if rc is None:
            return 0

        try:
            return await rc.incr(self._full_key(key))
        except Exception:
            logger.warning("Cache incr failed for key '%s'", key, exc_info=True)
            return 0
