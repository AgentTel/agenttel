"""The one Redis client every user shares: the bus, WebSocket tickets, agent memory, the LLM cache,
the ingest counters and the latency sketches.

When REDIS_URL is empty, the redis package isn't installed or the URL can't be used, no client is
kept (``configured`` is False) and each user does without Redis for the life of the process.
Otherwise the client is kept whether or not Redis answers at startup: a Redis that starts later is
used once it answers, and until then each user fails at once, as in any outage, and falls back as it
does then.

The pool is built for a Redis that restarts or drops connections (redis-py 8.1):

    a pooled socket the old server closed ──▶ replaced as it's taken from the pool, before a command is sent
    a socket that dies under a command ─────▶ the command is sent once more, at once, on a new socket
    Redis down (refused, unknown name) ─────▶ an error at once: two connect attempts, with no wait between
    a new connection nothing accepts ───────▶ an error after 2 s, the connect timeout, never retried
    a Redis that accepts and doesn't reply ─▶ an error after 5 s, the command timeout, never retried
    (paused, frozen, a proxy with nothing behind it; also a pooled socket to a host that went silent,
    until TCP keepalive drops it after about 45 s)

Only a ConnectionError is retried, so a command, or a whole pipeline, is sent again only when its
socket died under it. After a restart that retry finds Redis still down and fails, so nothing runs
twice: at worst a command the old server ran just before it stopped is reported as failed. A command
or a pipeline can run twice only when a server that stays up ran it and then cut the connection
before the reply came back: CLIENT KILL, a proxy's or a NAT's reset, a client evicted by
maxmemory-clients or client-output-buffer-limit (both off by default). That at-least-once case is
accepted. A timeout, the usual way a command runs and goes unanswered, is never retried: an XADD or
an HINCRBY sent twice would count twice.

Options in REDIS_URL's query string win over these settings (redis-py's from_url). build_client warns
about the two that undo them: ``retry_on_timeout``, and a ``socket_timeout`` the bus's read can't wait
within.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any

logger = logging.getLogger(__name__)

# redis is an optional dependency
try:
    import redis.asyncio as aioredis
except ImportError:
    aioredis = None  # type: ignore[assignment]
else:
    from redis.asyncio.retry import Retry
    from redis.backoff import NoBackoff
    from redis.exceptions import ConnectionError as RedisConnectionError
    from redis.exceptions import MaxConnectionsError
    from redis.maint_notifications import MaintNotificationsConfig

MAX_CONNECTIONS = 20
CONNECT_TIMEOUT_SECONDS = 2.0  # a new connection nothing accepts gives up after this; not retried
# Each reply waits up to this, the HELLO after a connect among them; not retried. Above the bus's
# BLOCK (redis_bus.READ_BLOCK_MS), or its every quiet read would time out.
COMMAND_TIMEOUT_SECONDS = 5.0
# How long a health check waits for Redis's PING: a Redis that accepts and never replies would
# otherwise hold the check for the command timeout.
PING_TIMEOUT_SECONDS = 1.0


def build_client(url: str, *, client_name: str | None = None) -> Any:
    """A redis.asyncio client with a pool of its own, set up as the module docstring says.

    No client name by default: redis-py fails a connection whose CLIENT SETNAME is refused, and a
    Redis user may be refused it (an ACL without ``client``, a renamed CLIENT command).
    """
    client = aioredis.from_url(
        url,
        decode_responses=True,
        max_connections=MAX_CONNECTIONS,
        # from_url gives the client a pool of its own, and that pool's default is no retry at all.
        # One more try, with no wait, and only on a ConnectionError.
        retry=Retry(NoBackoff(), 1, supported_errors=(RedisConnectionError,)),
        socket_connect_timeout=CONNECT_TIMEOUT_SECONDS,
        socket_timeout=COMMAND_TIMEOUT_SECONDS,
        # Open-source Redis sends no maintenance notifications, and while they're "auto" (the default
        # on RESP3) the pool hands out a connection without checking that its server hasn't closed it.
        # A Redis that does send them (Redis Software, Redis's managed service) is ignored as well: its
        # planned failovers get no relaxed timeouts, and are left to that check and the one retry.
        maint_notifications_config=MaintNotificationsConfig(enabled=False),
        client_name=client_name,
        # TCP keepalive is redis-py's default (idle 30 s, then 3 probes 5 s apart): it finds a socket
        # to a host that went away without closing it. It isn't passed, as a unix:// URL's connection
        # takes no such option. No health_check_interval: its PING costs a round trip before commands,
        # and on such a socket waits as long as the command would.
    )
    _warn_on_url_overrides(client)
    return client


def _warn_on_url_overrides(client: Any) -> None:
    """Say so when REDIS_URL's query string undoes what build_client set up."""
    from agenttel_server.platform.bus.redis_bus import READ_BLOCK_MS

    options = client.connection_pool.connection_kwargs
    if options.get("retry_on_timeout"):
        logger.warning(
            "REDIS_URL sets retry_on_timeout: a Redis command that times out is sent again, "
            "so an event or a count Redis already wrote can be written twice"
        )
    timeout = options.get("socket_timeout")
    if timeout is not None and timeout != COMMAND_TIMEOUT_SECONDS and timeout <= READ_BLOCK_MS / 1000:
        logger.warning(
            "REDIS_URL sets socket_timeout=%s: at or below the bus's %s s read, every quiet read "
            "times out, and the reader logs an error and waits 2 s each time",
            timeout,
            READ_BLOCK_MS / 1000,
        )


class RedisClient:
    """Async Redis singleton with graceful fallback."""

    def __init__(self) -> None:
        self._client: Any = None
        self._url: str = ""

    @property
    def configured(self) -> bool:
        """True when a client is kept: REDIS_URL is set and usable, whether or not Redis answers now."""
        return self._client is not None

    async def answering(self) -> bool | None:
        """For health checks: None when no client is kept (not configured), else whether Redis
        answered a PING within PING_TIMEOUT_SECONDS."""
        if self._client is None:
            return None
        try:
            return bool(await asyncio.wait_for(self._ping(), PING_TIMEOUT_SECONDS))
        except Exception:
            return False

    async def _ping(self) -> bool:
        try:
            return bool(await self._client.ping())
        except MaxConnectionsError:
            # Every pooled connection is in use, which says nothing about Redis: ask on one of its own.
            pool = self._client.connection_pool
            connection = pool.connection_class(**pool.connection_kwargs)
            try:
                await connection.send_command("PING")
                return await connection.read_response() in ("PONG", b"PONG", True)
            finally:
                await connection.disconnect()

    @property
    def client(self) -> Any:
        """Return the underlying redis.asyncio client, or None."""
        return self._client

    async def initialize(self, url: str, *, client_name: str | None = None) -> bool:
        """Build and keep the client for ``url``. Whether Redis answered its first PING.

        Skips (no client kept) when the URL is empty, the redis package isn't installed or the URL
        can't be used. A Redis that doesn't answer yet keeps the client: it is used once Redis answers.
        """
        if not url:
            logger.info("Redis not configured (REDIS_URL empty) — using in-memory fallbacks")
            return False

        if aioredis is None:
            logger.warning("redis package not installed — using in-memory fallbacks")
            return False

        previous, self._client = self._client, None
        if previous is not None:  # from an earlier initialize: this one replaces it, failed or not
            with contextlib.suppress(Exception):
                await previous.aclose()
        self._url = url
        try:
            client = build_client(url, client_name=client_name)
        except Exception as e:
            logger.warning("REDIS_URL can't be used (%s) — using in-memory fallbacks", e)
            return False
        self._client = client
        where = url.split("@")[-1] if "@" in url else url
        try:
            await client.ping()
        except Exception as e:
            logger.warning("Redis not reached (%s) — it is used once it answers", e)
            return False
        logger.info("Redis connected: %s", where)
        return True

    async def close(self) -> None:
        """Close the Redis connection pool."""
        if self._client is not None:
            client, self._client = self._client, None  # not kept, even if closing it fails
            await client.aclose()
            logger.info("Redis connection closed")

    # Convenience methods for common operations

    async def get(self, key: str) -> str | None:
        if not self.configured:
            return None
        return await self._client.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> bool:
        if not self.configured:
            return False
        await self._client.set(key, value, ex=ex)
        return True

    async def delete(self, key: str) -> bool:
        if not self.configured:
            return False
        await self._client.delete(key)
        return True

    async def incr(self, key: str) -> int:
        if not self.configured:
            return 0
        return await self._client.incr(key)

    async def hset(self, key: str, mapping: dict[str, str]) -> bool:
        if not self.configured:
            return False
        await self._client.hset(key, mapping=mapping)
        return True

    async def hgetall(self, key: str) -> dict[str, str]:
        if not self.configured:
            return {}
        return await self._client.hgetall(key)

    async def hincrby(self, key: str, field: str, amount: int = 1) -> int:
        if not self.configured:
            return 0
        return await self._client.hincrby(key, field, amount)

    async def hincrbyfloat(self, key: str, field: str, amount: float) -> float:
        if not self.configured:
            return 0.0
        return await self._client.hincrbyfloat(key, field, amount)


# Module-level singleton
redis_client = RedisClient()
