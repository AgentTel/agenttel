"""Ingestion statistics tracking via Redis atomic counters.

Tracks both global (platform-wide) and per-tenant ingestion volumes.
Per-tenant usage counters record how many spans, metrics, and logs each
tenant ingests per calendar month.

Per-tenant counts also go to the PostgreSQL ``ingest_usage`` table (daily
aggregates) so the usage counts survive Redis restarts. Redis is the real-time
counter; Postgres is the durable record, written in batches:

    request ──▶ Redis counters (one pipelined round trip)
            └─▶ this process's pending usage per (tenant, signal, day)
    every USAGE_FLUSH_SECONDS, and at shutdown ──▶ one UPSERT per pending key

so Postgres writes don't grow with request rate: an UPSERT per request made
concurrent requests queue on the same row and on its commit (seen in a 2,000 spans/s
soak). A failed flush keeps the counts for the next one.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from datetime import datetime, timezone

from agenttel_server.platform.redis_client import redis_client

logger = logging.getLogger(__name__)

# Redis key prefixes
_PREFIX = "agenttel:ingest:stats"
_TENANT_PREFIX = "agenttel:ingest:tenant"
_MONTHLY_PREFIX = "agenttel:ingest:monthly"

USAGE_FLUSH_SECONDS = 30


def _monthly_key(tenant_id: str) -> str:
    """Return the Redis hash key for the current calendar month."""
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    return f"{_MONTHLY_PREFIX}:{tenant_id}:{month}"


def _tenant_key(tenant_id: str) -> str:
    """Return the Redis hash key for a tenant's all-time counters."""
    return f"{_TENANT_PREFIX}:{tenant_id}"


class IngestStats:
    """Track ingestion throughput and error rates using Redis atomic counters.

    Falls back to in-memory counters when Redis is unavailable.
    """

    def __init__(self) -> None:
        self._local_spans_total: int = 0
        self._local_spans_errors: int = 0
        self._local_metrics_total: int = 0
        self._local_logs_total: int = 0
        self._started_at: float = time.monotonic()
        # Per-tenant in-memory fallback: {tenant_id: {field: count}}
        self._local_tenant: dict[str, dict[str, int]] = {}
        # Usage not yet in Postgres: {(tenant_id, signal_type, day): count}
        self._pending_usage: dict[tuple[str, str, str], int] = {}

    def _local_tenant_incr(self, tenant_id: str, field: str, amount: int) -> None:
        """Increment an in-memory per-tenant counter."""
        bucket = self._local_tenant.setdefault(tenant_id, {})
        bucket[field] = bucket.get(field, 0) + amount

    def _count_usage(self, tenant_id: str, signal_type: str, count: int) -> None:
        """Add to the usage the next ``flush_usage()`` writes to Postgres."""
        if count <= 0:
            return
        key = (tenant_id, signal_type, datetime.now(timezone.utc).strftime("%Y-%m-%d"))
        self._pending_usage[key] = self._pending_usage.get(key, 0) + count

    async def flush_usage(self) -> None:
        """Write the usage counted since the last flush to ``ingest_usage``; keep it on failure.

        A key's count leaves the pending map only once its write returns, so a flush
        cancelled at shutdown leaves the rest for the final flush.
        """
        if not self._pending_usage:
            return
        from agenttel_server.data.storage import storage

        for key, count in list(self._pending_usage.items()):
            tenant_id, signal_type, day = key
            try:
                await storage.record_ingest_usage(tenant_id, signal_type, count, day=day)
            except Exception:
                logger.warning("Ingest usage for tenant %s not stored; retrying next flush", tenant_id, exc_info=True)
                continue
            remaining = self._pending_usage.get(key, 0) - count  # requests may have added more meanwhile
            if remaining > 0:
                self._pending_usage[key] = remaining
            else:
                self._pending_usage.pop(key, None)

    async def usage_flush_loop(self) -> None:
        while True:
            await asyncio.sleep(USAGE_FLUSH_SECONDS)
            await self.flush_usage()

    async def _incr_redis(self, increments: list[tuple[str, str, int]], *, last_ingest: bool = False) -> None:
        """Apply hash increments (and the last-ingest time) in one round trip."""
        if not redis_client.configured:
            return
        with contextlib.suppress(Exception):
            pipe = redis_client.client.pipeline(transaction=False)
            for key, field, amount in increments:
                pipe.hincrby(key, field, amount)
            if last_ingest:
                pipe.set(f"{_PREFIX}:last_ingest", datetime.now(timezone.utc).isoformat(), ex=86400)
            await pipe.execute()

    async def record_spans(self, count: int = 1, errors: int = 0, tenant_id: str | None = None) -> None:
        """Record span ingestion (global + per-tenant)."""
        self._local_spans_total += count
        self._local_spans_errors += errors
        increments = [(_PREFIX, "spans_total", count)]
        if errors > 0:
            increments.append((_PREFIX, "spans_errors", errors))
        if tenant_id:
            self._local_tenant_incr(tenant_id, "spans_total", count)
            if errors > 0:
                self._local_tenant_incr(tenant_id, "spans_errors", errors)
            for key in (_tenant_key(tenant_id), _monthly_key(tenant_id)):
                increments.append((key, "spans_total", count))
                if errors > 0:
                    increments.append((key, "spans_errors", errors))
            self._count_usage(tenant_id, "spans", count)
        await self._incr_redis(increments, last_ingest=True)

    async def record_metrics(self, count: int = 1, tenant_id: str | None = None) -> None:
        """Record metrics ingestion (global + per-tenant)."""
        self._local_metrics_total += count
        increments = [(_PREFIX, "metrics_total", count)]
        if tenant_id:
            self._local_tenant_incr(tenant_id, "metrics_total", count)
            increments += [(_tenant_key(tenant_id), "metrics_total", count),
                           (_monthly_key(tenant_id), "metrics_total", count)]
            self._count_usage(tenant_id, "metrics", count)
        await self._incr_redis(increments)

    async def record_logs(self, count: int = 1, tenant_id: str | None = None) -> None:
        """Record logs ingestion (global + per-tenant)."""
        self._local_logs_total += count
        increments = [(_PREFIX, "logs_total", count)]
        if tenant_id:
            self._local_tenant_incr(tenant_id, "logs_total", count)
            increments += [(_tenant_key(tenant_id), "logs_total", count),
                           (_monthly_key(tenant_id), "logs_total", count)]
            self._count_usage(tenant_id, "logs", count)
        await self._incr_redis(increments)

    async def get_stats(self) -> dict:
        """Return current global ingestion statistics."""
        uptime = time.monotonic() - self._started_at

        if redis_client.configured:
            try:
                raw = await redis_client.hgetall(_PREFIX)
                spans_total = int(raw.get("spans_total", 0))
                spans_errors = int(raw.get("spans_errors", 0))
                metrics_total = int(raw.get("metrics_total", 0))
                logs_total = int(raw.get("logs_total", 0))
                last_ingest_raw = await redis_client.get(f"{_PREFIX}:last_ingest")
                last_ingest = last_ingest_raw if last_ingest_raw else None
            except Exception:
                spans_total = self._local_spans_total
                spans_errors = self._local_spans_errors
                metrics_total = self._local_metrics_total
                logs_total = self._local_logs_total
                last_ingest = None
        else:
            spans_total = self._local_spans_total
            spans_errors = self._local_spans_errors
            metrics_total = self._local_metrics_total
            logs_total = self._local_logs_total
            last_ingest = None

        spans_per_sec = spans_total / uptime if uptime > 0 else 0
        error_rate = (spans_errors / spans_total * 100) if spans_total > 0 else 0

        return {
            "spans": {
                "total": spans_total,
                "errors": spans_errors,
                "error_rate_pct": round(error_rate, 2),
                "per_second": round(spans_per_sec, 2),
            },
            "metrics": {
                "total": metrics_total,
            },
            "logs": {
                "total": logs_total,
            },
            "last_ingest_at": last_ingest,
            "uptime_seconds": round(uptime, 2),
            "redis_backed": redis_client.configured,
        }

    async def get_tenant_stats(self, tenant_id: str) -> dict:
        """Return ingestion statistics for a specific tenant.

        Returns both all-time totals and current-month usage.
        """
        read_redis = False
        if redis_client.configured:
            try:
                all_time = await redis_client.hgetall(_tenant_key(tenant_id))
                monthly = await redis_client.hgetall(_monthly_key(tenant_id))
                read_redis = True
            except Exception:
                all_time = self._local_tenant.get(tenant_id, {})
                monthly = {}
        else:
            all_time = self._local_tenant.get(tenant_id, {})
            monthly = {}

        def _extract(src: dict, fallback: dict | None = None) -> dict:
            src = {k: int(v) for k, v in src.items()} if src else {}
            if not src and fallback:
                src = {k: int(v) for k, v in fallback.items()}
            spans = src.get("spans_total", 0)
            return {
                "spans": {
                    "total": spans,
                    "errors": src.get("spans_errors", 0),
                    "error_rate_pct": round(
                        src.get("spans_errors", 0) / spans * 100, 2
                    ) if spans > 0 else 0,
                },
                "metrics": {"total": src.get("metrics_total", 0)},
                "logs": {"total": src.get("logs_total", 0)},
            }

        month = datetime.now(timezone.utc).strftime("%Y-%m")
        local = self._local_tenant.get(tenant_id, {})

        return {
            "tenant_id": tenant_id,
            "all_time": _extract(all_time, local),
            "current_month": {
                "period": month,
                # Without a Redis read, this process's counts, as for the totals.
                **_extract(monthly, local if not read_redis else None),
            },
        }

    async def get_tenant_monthly_stats(self, tenant_id: str, month: str) -> dict:
        """Return ingestion statistics for a tenant in a specific month.

        Args:
            tenant_id: The tenant identifier.
            month: Calendar month in ``YYYY-MM`` format.
        """
        key = f"{_MONTHLY_PREFIX}:{tenant_id}:{month}"
        if redis_client.configured:
            try:
                raw = await redis_client.hgetall(key)
            except Exception:
                raw = {}
        else:
            raw = {}

        data = {k: int(v) for k, v in raw.items()} if raw else {}
        spans = data.get("spans_total", 0)

        return {
            "tenant_id": tenant_id,
            "period": month,
            "spans": {
                "total": spans,
                "errors": data.get("spans_errors", 0),
                "error_rate_pct": round(
                    data.get("spans_errors", 0) / spans * 100, 2
                ) if spans > 0 else 0,
            },
            "metrics": {"total": data.get("metrics_total", 0)},
            "logs": {"total": data.get("logs_total", 0)},
        }

    async def reset(self) -> None:
        """Reset all counters (useful for testing)."""
        self._local_spans_total = 0
        self._local_spans_errors = 0
        self._local_metrics_total = 0
        self._local_logs_total = 0
        self._local_tenant.clear()
        self._pending_usage.clear()
        self._started_at = time.monotonic()
        if redis_client.configured:
            try:
                await redis_client.delete(_PREFIX)
                await redis_client.delete(f"{_PREFIX}:last_ingest")
            except Exception:
                pass


ingest_stats = IngestStats()
