"""Redis client singleton — optional dependency for caching, pub/sub, rate limiting.

When REDIS_URL is empty or Redis is unavailable, all operations gracefully
degrade to no-ops so the platform works without Redis.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

# redis is an optional dependency
try:
    import redis.asyncio as aioredis
except ImportError:
    aioredis = None  # type: ignore[assignment]


class RedisClient:
    """Async Redis singleton with graceful fallback."""

    def __init__(self) -> None:
        self._client: Any = None
        self._url: str = ""

    @property
    def available(self) -> bool:
        """True when a Redis connection is active."""
        return self._client is not None

    @property
    def client(self) -> Any:
        """Return the underlying redis.asyncio client, or None."""
        return self._client

    async def initialize(self, url: str) -> None:
        """Connect to Redis. Silently skips if URL is empty or redis not installed."""
        if not url:
            logger.info("Redis not configured (REDIS_URL empty) — using in-memory fallbacks")
            return

        if aioredis is None:
            logger.warning("redis package not installed — using in-memory fallbacks")
            return

        self._url = url
        try:
            self._client = aioredis.from_url(
                url,
                decode_responses=True,
                max_connections=20,
            )
            # Verify connection
            await self._client.ping()
            logger.info("Redis connected: %s", url.split("@")[-1] if "@" in url else url)
        except Exception as e:
            logger.warning("Redis connection failed (%s) — using in-memory fallbacks", e)
            self._client = None

    async def close(self) -> None:
        """Close the Redis connection pool."""
        if self._client is not None:
            await self._client.aclose()
            self._client = None
            logger.info("Redis connection closed")

    # Convenience methods for common operations

    async def get(self, key: str) -> str | None:
        if not self.available:
            return None
        return await self._client.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> bool:
        if not self.available:
            return False
        await self._client.set(key, value, ex=ex)
        return True

    async def delete(self, key: str) -> bool:
        if not self.available:
            return False
        await self._client.delete(key)
        return True

    async def incr(self, key: str) -> int:
        if not self.available:
            return 0
        return await self._client.incr(key)

    async def hset(self, key: str, mapping: dict[str, str]) -> bool:
        if not self.available:
            return False
        await self._client.hset(key, mapping=mapping)
        return True

    async def hgetall(self, key: str) -> dict[str, str]:
        if not self.available:
            return {}
        return await self._client.hgetall(key)

    async def hincrby(self, key: str, field: str, amount: int = 1) -> int:
        if not self.available:
            return 0
        return await self._client.hincrby(key, field, amount)

    async def hincrbyfloat(self, key: str, field: str, amount: float) -> float:
        if not self.available:
            return 0.0
        return await self._client.hincrbyfloat(key, field, amount)


# Module-level singleton
redis_client = RedisClient()
