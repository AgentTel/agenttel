"""Ingest keys the server turned away lately, for the first-run screen (platform admins only).

    ingest auth: no such key, or a revoked one ──▶ rejected_keys.record(presented key)
        per minute: a count, and up to MAX_PREFIXES distinct prefixes (first 8 characters)
        kept in Redis, so the API process sees what every ingest process turned away;
        without Redis, in this process's ring of the last few minutes
    GET /api/onboarding/verify-telemetry ──▶ rejected_keys.recent()
        {count, window_minutes: 5, key_prefixes}: the last 5 minutes, in whole minutes
        (the window starts at the minute 5 minutes ago began), newest prefix first

Server-wide: a key nobody has can't be traced to a tenant. Only a key's first 8
characters are kept, and a value of 8 characters or fewer keeps no prefix at all,
so no whole key is ever stored or shown. One pipelined Redis round trip per
rejection, as ingest stats take one per request.
"""

from __future__ import annotations

import contextlib
import logging
import time
from collections import OrderedDict

from agenttel_server.platform.redis_client import redis_client

logger = logging.getLogger(__name__)

WINDOW_MINUTES = 5
PREFIX_CHARS = 8
MAX_PREFIXES = 10

_REDIS_PREFIX = "agenttel:ingest:rejected"
_BUCKET_TTL_SEC = (WINDOW_MINUTES + 2) * 60
_COUNT = "count"
_PREFIX_FIELD = "p:"


def key_prefix(presented_key: str) -> str | None:
    """The first PREFIX_CHARS characters, or None when that would be the whole value."""
    if len(presented_key) <= PREFIX_CHARS:
        return None
    return "".join(c if c.isprintable() and not c.isspace() else "?" for c in presented_key[:PREFIX_CHARS])


def _bucket_key(minute: int) -> str:
    return f"{_REDIS_PREFIX}:{minute}"


class _Minute:
    __slots__ = ("count", "prefixes")

    def __init__(self) -> None:
        self.count = 0
        self.prefixes: dict[str, float] = {}  # prefix -> when last rejected (epoch seconds)


class RejectedKeys:
    """Rejected ingest keys per minute: in Redis when there is one, and in this process."""

    def __init__(self) -> None:
        self._minutes: OrderedDict[int, _Minute] = OrderedDict()

    @staticmethod
    def _now() -> float:
        return time.time()

    async def record(self, presented_key: str) -> None:
        """Count one rejected key; keep its prefix while the minute has fewer than MAX_PREFIXES."""
        now = self._now()
        minute = int(now // 60)
        bucket = self._minutes.get(minute)
        if bucket is None:
            bucket = self._minutes[minute] = _Minute()
            while self._minutes and next(iter(self._minutes)) < minute - WINDOW_MINUTES:
                self._minutes.popitem(last=False)
        bucket.count += 1
        prefix = key_prefix(presented_key)
        keep = prefix is not None and (prefix in bucket.prefixes or len(bucket.prefixes) < MAX_PREFIXES)
        if keep:
            bucket.prefixes[prefix] = now  # type: ignore[index]
        if not redis_client.configured:
            return
        with contextlib.suppress(Exception):
            key = _bucket_key(minute)
            pipe = redis_client.client.pipeline(transaction=False)
            pipe.hincrby(key, _COUNT, 1)
            if keep:
                pipe.hset(key, f"{_PREFIX_FIELD}{prefix}", repr(now))
            pipe.expire(key, _BUCKET_TTL_SEC)
            await pipe.execute()

    async def recent(self) -> dict:
        """``{count, window_minutes, key_prefixes}`` for the last WINDOW_MINUTES whole minutes."""
        now_minute = int(self._now() // 60)
        minutes = range(now_minute - WINDOW_MINUTES, now_minute + 1)
        buckets: list[tuple[int, dict[str, float]]] = []
        if redis_client.configured:
            try:
                buckets = await self._read_redis(minutes)
            except Exception:
                logger.debug("Rejected ingest keys unreadable from Redis; showing this process's", exc_info=True)
                buckets = self._read_local(minutes)
        else:
            buckets = self._read_local(minutes)
        count = sum(c for c, _ in buckets)
        newest: dict[str, float] = {}
        for _, prefixes in buckets:
            for prefix, when in prefixes.items():
                newest[prefix] = max(when, newest.get(prefix, 0.0))
        ordered = sorted(newest, key=lambda p: (-newest[p], p))[:MAX_PREFIXES]
        return {"count": count, "window_minutes": WINDOW_MINUTES, "key_prefixes": ordered}

    def _read_local(self, minutes: range) -> list[tuple[int, dict[str, float]]]:
        return [
            (bucket.count, dict(bucket.prefixes))
            for minute, bucket in self._minutes.items() if minute in minutes
        ]

    @staticmethod
    async def _read_redis(minutes: range) -> list[tuple[int, dict[str, float]]]:
        pipe = redis_client.client.pipeline(transaction=False)
        for minute in minutes:
            pipe.hgetall(_bucket_key(minute))
        buckets = []
        for raw in await pipe.execute():
            prefixes: dict[str, float] = {}
            for field, value in (raw or {}).items():
                if field.startswith(_PREFIX_FIELD):
                    with contextlib.suppress(ValueError):
                        prefixes[field[len(_PREFIX_FIELD):][:PREFIX_CHARS]] = float(value)
            buckets.append((int((raw or {}).get(_COUNT, 0)), prefixes))
        return buckets

    async def clear(self) -> None:
        """Forget every rejection (tests)."""
        now_minute = int(self._now() // 60)
        self._minutes.clear()
        if redis_client.configured:
            with contextlib.suppress(Exception):
                for minute in range(now_minute - WINDOW_MINUTES - 2, now_minute + 2):
                    await redis_client.delete(_bucket_key(minute))


rejected_keys = RejectedKeys()
