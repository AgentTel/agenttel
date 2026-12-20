"""Streaming aggregator — flushes local DDSketches and error counters to Redis
and writes cross-instance percentile and error-rate metrics to storage.

Two background loops (registered in main.lifespan when slo_streaming_p99_enabled
or slo_streaming_error_rate_enabled is True; each flag gates its own part):

* `flush_loop`: every FLUSH_INTERVAL_SEC, pops closed minute-buckets out of
  SketchStore and writes each one to a per-instance Redis key
  ``sketch:{tenant}:{svc}:{op}:{bucket}:{instance_id}``. Per-instance keys
  avoid cross-instance write races without Lua. A minute stays visible to
  the aggregate pass until its write succeeds (a failed write keeps it for
  the next flush), and spans that arrive late for a minute already flushed
  are merged into the stored sketch rather than overwriting it.

* `aggregate_loop`: every AGGREGATE_INTERVAL_SEC, SCANs all sketch keys,
  merges the last AGGREGATE_WINDOW_BUCKETS minutes per (tenant, svc, op)
  across instances, computes p50/p95/p99, upserts those to the metrics
  table and writes them as metric points to the telemetry store.

Error counters (``error_counters.py``) ride the same loops: closed minutes go to
``errcount:{tenant}:{svc}:{op}:{bucket}`` with HINCRBYFLOAT (weighted; one shared hash per key,
so instances sum), and the aggregate pass writes ``computed_error_rate`` =
errors / total over the same window, skipping operations with no spans in it,
and ``computed_span_count`` = total (0 when the window is empty), which the SLO
agent uses as its sample size.

Why proto-over-base64 in Redis: the platform's RedisClient runs with
``decode_responses=True`` so all GETs are UTF-8 decoded. Binary protobuf
bytes don't survive that, so we base64-encode the proto on write and
decode on read. ~33% size overhead, but bulletproof and lets the rest of
the platform keep its decoded-string default.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import socket
import time
from datetime import datetime, timedelta, timezone

from ddsketch import DDSketch
from ddsketch.pb.ddsketch_pb2 import DDSketch as DDSketchPb
from ddsketch.pb.proto import DDSketchProto

from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.models.telemetry_store import MetricPoint, OperationKey, SliBucket
from agenttel_server.platform import prometheus
from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.platform.redis_client import redis_client
from agenttel_server.platform.telemetry.baselines import baseline_window, hourly_baselines
from agenttel_server.platform.telemetry.error_counters import error_counter_store
from agenttel_server.platform.telemetry.sketches import (
    DDSKETCH_ALPHA,
    SketchKey,
    current_minute_bucket,
    sketch_store,
)
from agenttel_server.platform.telemetry_store import telemetry_store
from agenttel_server.platform.telemetry_store.base import MAX_KEYS_PER_CALL

try:
    from redis.exceptions import ConnectionError as RedisConnectionError
    from redis.exceptions import TimeoutError as RedisTimeoutError

    _STALLS: tuple[type[BaseException], ...] = (RedisConnectionError, RedisTimeoutError)
except ImportError:  # redis is optional (redis_client.py); without it no client is kept
    _STALLS = ()

logger = logging.getLogger(__name__)

FLUSH_INTERVAL_SEC = 10
AGGREGATE_INTERVAL_SEC = 15
REDIS_KEY_TTL_SEC = 900
AGGREGATE_WINDOW_BUCKETS = 5
LOCAL_UNFLUSHED_DROP_MIN = 15

# Baselines (baselines.py): the median of hourly values over the trailing week, from the
# telemetry store's hourly SLI buckets (hours with traffic only), refreshed hourly, and
# only once a day's worth of such hours exists.
BASELINE_INTERVAL_SEC = 3600

_instance_id = f"{socket.gethostname()}-{os.getpid()}"


def _redis_key(key: SketchKey) -> str:
    return (
        f"sketch:{key.tenant_id}:{key.service_name}:{key.operation_name}"
        f":{key.bucket}:{_instance_id}"
    )


def _scan_pattern(tenant: str, svc: str, op: str) -> str:
    return f"sketch:{tenant}:{svc}:{op}:*"


def _counter_key(key: SketchKey) -> str:
    """One hash per (tenant, svc, op, minute), shared by all instances."""
    return f"errcount:{key.tenant_id}:{key.service_name}:{key.operation_name}:{key.bucket}"


def _serialize_sketch(sketch: DDSketch) -> str:
    """DDSketch → proto → bytes → base64 str (Redis-safe with decode_responses=True)."""
    proto_bytes = DDSketchProto.to_proto(sketch).SerializeToString()
    return base64.b64encode(proto_bytes).decode("ascii")


def _deserialize_sketch(payload: str | bytes | None) -> DDSketch | None:
    """base64 str → bytes → proto → DDSketch. Returns None on any decoding failure."""
    if payload is None:
        return None
    try:
        if isinstance(payload, bytes):
            payload = payload.decode("ascii")
        proto_bytes = base64.b64decode(payload)
        pb = DDSketchPb()
        pb.ParseFromString(proto_bytes)
        return DDSketchProto.from_proto(pb)
    except Exception:
        return None


class SketchAggregator:
    """Owns the two background loops described in the module docstring.

    Redis down or not answering (a client is kept, but Redis refuses, or times out):

        flush      the first connection error or timeout ends that flush; what wasn't written stays
                   local for the next one, up to LOCAL_UNFLUSHED_DROP_MIN minutes, then is dropped
        aggregate  the first connection error or timeout stops Redis reads for the rest of the pass,
                   so a Redis that never answers costs one timeout a pass, not one per operation. An
                   operation with local data is written from it; one with none keeps its last values
                   (an ingest-free worker has none, and 0 would read as no traffic)
    """

    def __init__(self) -> None:
        self._baselines_written_at: float | None = None  # monotonic
        # Server-computed metric points queued during a pass, per tenant (_flush_points).
        self._pending_points: dict[str, list[MetricPoint]] = {}
        # Redis stalled during this aggregate pass: no more Redis reads until the next one.
        self._redis_stalled = False

    def _reads_redis(self) -> bool:
        return redis_client.configured and not self._redis_stalled

    def _stalled(self, error: BaseException) -> bool:
        """Note a connection error or timeout: Redis reads stop for the rest of the pass."""
        if isinstance(error, _STALLS):
            self._redis_stalled = True
        return self._redis_stalled

    async def flush_loop(self) -> None:
        while True:
            try:
                await self._flush_once()
            except Exception:
                logger.exception("sketch flush_once failed")
            await asyncio.sleep(FLUSH_INTERVAL_SEC)

    async def aggregate_loop(self) -> None:
        while True:
            try:
                await self._aggregate_once()
            except Exception:
                logger.exception("sketch aggregate_once failed")
            await asyncio.sleep(AGGREGATE_INTERVAL_SEC)

    async def _flush_once(self) -> None:
        now_bucket = current_minute_bucket()
        try:
            if redis_client.configured and await self._flush_sketches(now_bucket):
                await self._flush_counters(now_bucket)
        finally:
            # Whatever wasn't written (no client, a failed or a skipped write) is kept for the next
            # flush, and the local merge still serves it, but only for so long: bound local memory.
            self._drop_stale(now_bucket)

    def _drop_stale(self, now_bucket: int) -> None:
        dropped = 0
        for key in sketch_store.closed_buckets(now_bucket):
            if (now_bucket - key.bucket) > LOCAL_UNFLUSHED_DROP_MIN:
                sketch_store.pop(key)
                dropped += 1
        for key in error_counter_store.closed_buckets(now_bucket):
            if (now_bucket - key.bucket) > LOCAL_UNFLUSHED_DROP_MIN:
                error_counter_store.pop(key)
                dropped += 1
        if dropped:
            logger.warning(
                "Redis unavailable; dropped %d stale local closed buckets",
                dropped,
            )

    async def _flush_sketches(self, now_bucket: int) -> bool:
        """Write closed minutes to Redis. False when Redis stalled, which ends the flush."""
        start = time.monotonic()
        closed = sketch_store.closed_buckets(now_bucket)
        if not closed:
            return True

        flushed = 0
        for key in closed:
            # Taken out but still visible to merges until the write ends; a
            # failed write puts it back for the next flush.
            sketch = sketch_store.take_for_flush(key)
            if sketch is None:
                continue
            ok = False
            try:
                redis_key = _redis_key(key)
                # Spans that arrive late for a minute this instance already
                # flushed must add to that minute, not overwrite it.
                stored = _deserialize_sketch(await redis_client.client.get(redis_key))
                if stored is not None:
                    stored.merge(sketch)
                    sketch = stored
                await redis_client.client.set(
                    redis_key, _serialize_sketch(sketch), ex=REDIS_KEY_TTL_SEC,
                )
                ok = True
                flushed += 1
            except Exception as e:
                if isinstance(e, _STALLS):
                    # Redis refused or didn't answer: the rest would wait as long each. Next flush.
                    logger.warning("Redis not answering (%s); sketches and counters wait for the next flush", e)
                    return False
                logger.warning("Failed to flush sketch %s", key, exc_info=True)
            finally:
                sketch_store.finish_flush(key, ok)

        duration = time.monotonic() - start
        logger.info("sketch flush: wrote %d sketches in %.2fs", flushed, duration)
        return True

    async def _flush_counters(self, now_bucket: int) -> None:
        closed = error_counter_store.closed_buckets(now_bucket)
        if not closed:
            return
        # Taken out but still counted until the write ends; a failed write puts
        # them back for the next flush.
        taken = []
        for key in closed:
            counts = error_counter_store.take_for_flush(key)
            if counts is not None:
                taken.append((key, counts))
        if not taken:
            return
        ok = False
        try:
            pipe = redis_client.client.pipeline(transaction=False)
            for key, (total, errors) in taken:
                redis_key = _counter_key(key)
                pipe.hincrbyfloat(redis_key, "total", total)
                pipe.hincrbyfloat(redis_key, "errors", errors)
                pipe.expire(redis_key, REDIS_KEY_TTL_SEC)
            await pipe.execute()
            ok = True
        except Exception:
            logger.warning("Failed to flush %d error counters", len(taken), exc_info=True)
        finally:
            for key, _ in taken:
                error_counter_store.finish_flush(key, ok)

    async def _aggregate_once(self) -> None:
        # Each operation is written under its own tenant; put the caller's
        # tenant back afterwards so a direct call doesn't leak the last one.
        caller_tenant = get_tenant_id()
        self._redis_stalled = False
        try:
            with prometheus.background_pass("aggregate"):
                await self._aggregate_all()
        finally:
            set_tenant_id(caller_tenant)
            self._redis_stalled = False  # a stall lasts one pass, not until the next one starts

    async def _aggregate_all(self) -> None:
        start = time.monotonic()
        baselines_due = (
            self._baselines_written_at is None
            or start - self._baselines_written_at >= BASELINE_INTERVAL_SEC
        )
        # Union of (tenant, svc, op) tuples from local current buckets AND
        # Redis keys — covers the post-restart case where Redis has fresh
        # data for ops not yet receiving new spans on this instance.
        tuples = set(sketch_store.active_keys()) | error_counter_store.active_keys()
        if self._reads_redis():
            try:
                for match, min_parts in (("sketch:*", 6), ("errcount:*", 5)):
                    async for raw in redis_client.client.scan_iter(match=match, count=200):
                        key_str = raw.decode() if isinstance(raw, bytes) else raw
                        parts = key_str.split(":")
                        if len(parts) >= min_parts:
                            tuples.add((parts[1], parts[2], parts[3]))
            except Exception as e:
                self._stalled(e)
                logger.warning(
                    "Redis SCAN for tuple discovery failed", exc_info=True,
                )

        processed = 0
        for tenant_id, svc, op in tuples:
            try:
                # storage.record_metrics reads tenant_id from the ContextVar
                # (postgres.py:947). Set it per write so each merged metric
                # lands under the right tenant.
                set_tenant_id(tenant_id)
                if settings.slo_streaming_error_rate_enabled:
                    await self._write_error_rate(tenant_id, svc, op)
                if not settings.slo_streaming_p99_enabled:
                    processed += 1
                    continue
                merged, complete = await self._merge_recent_buckets(tenant_id, svc, op)
                if merged is None and not complete:
                    # Redis couldn't be read and this process has no data: keep the last values.
                    continue
                if merged is None:
                    # No data in window — write 0, which readers of the
                    # operation metrics treat as absent (prefer_server).
                    await storage.record_metrics(svc, op, {
                        "computed_latency_p50_ms": 0.0,
                        "computed_latency_p95_ms": 0.0,
                        "computed_latency_p99_ms": 0.0,
                    })
                    continue

                p50 = float(merged.get_quantile_value(0.5))
                p95 = float(merged.get_quantile_value(0.95))
                p99 = float(merged.get_quantile_value(0.99))

                await storage.record_metrics(svc, op, {
                    "computed_latency_p50_ms": p50,
                    "computed_latency_p95_ms": p95,
                    "computed_latency_p99_ms": p99,
                })
                now = datetime.now(timezone.utc)
                await self._write_points(tenant_id, svc, op, now, {
                    "computed_latency_p50_ms": p50,
                    "computed_latency_p95_ms": p95,
                    "computed_latency_p99_ms": p99,
                })
                processed += 1
            except Exception:
                logger.exception(
                    "sketch aggregate failed for %s/%s/%s", tenant_id, svc, op,
                )

        if baselines_due:
            # After the live values, and in their own try per tenant: a telemetry
            # store outage skips only the baselines.
            await self._write_all_baselines(tuples)
            self._baselines_written_at = start
        await self._flush_points()
        duration = time.monotonic() - start
        logger.info(
            "sketch aggregate: processed %d (tenant,svc,op) in %.2fs",
            processed, duration,
        )

    async def _write_all_baselines(self, tuples: set[tuple[str, str, str]]) -> None:
        """Median-of-hourly baselines for every operation, one batched store call per tenant.

        Hours with no traffic are skipped: the SLI series is dense, and a
        median over empty hours would write a baseline of 0. An operation needs BASELINE_MIN_HOURS hours with
        traffic before it gets a baseline.
        """
        by_tenant: dict[str, list[OperationKey]] = {}
        for tenant_id, svc, op in tuples:
            by_tenant.setdefault(tenant_id, []).append(OperationKey(svc, op))
        now = datetime.now(timezone.utc)
        start, end = baseline_window(now)
        for tenant_id, keys in by_tenant.items():
            try:
                for i in range(0, len(keys), MAX_KEYS_PER_CALL):
                    chunk = sorted(keys)[i:i + MAX_KEYS_PER_CALL]
                    # All spans, as the current values these baselines are compared with are. A
                    # proposal's normal is the SLI's, over the same hours (reads.baseline_normals).
                    series = await telemetry_store.sli_series(
                        tenant_id, chunk, start, end, timedelta(hours=1), all_spans=True, now=now,
                    )
                    for key, result in series.items():
                        await self._write_baselines(tenant_id, key, result.buckets, end)
            except Exception:
                logger.warning("baselines skipped for tenant %s this pass", tenant_id, exc_info=True)

    async def _write_baselines(
        self, tenant_id: str, key: OperationKey, hours: list[SliBucket], now: datetime,
    ) -> None:
        found = hourly_baselines(hours)
        enabled = {
            "error_rate": ("computed_baseline_error_rate", settings.slo_streaming_error_rate_enabled),
            "latency_p99_ms": ("computed_baseline_latency_p99_ms", settings.slo_streaming_p99_enabled),
        }
        baselines = {enabled[name][0]: value for name, value in found.items() if enabled[name][1]}
        if not baselines:
            return
        set_tenant_id(tenant_id)
        await storage.record_metrics(key.service_name, key.operation_name, baselines)
        await self._write_points(tenant_id, key.service_name, key.operation_name, now, baselines)

    async def _write_points(
        self, tenant_id: str, svc: str, op: str, when: datetime, values: dict[str, float],
    ) -> None:
        """Queue server-computed values as metric points; ``_flush_points`` writes them.

        One write per tenant per pass: on ClickHouse each insert waits for its
        flush (~200 ms), so a write per operation made the pass take minutes.
        """
        self._pending_points.setdefault(tenant_id, []).extend(
            MetricPoint(service_name=svc, operation_name=op, metric_name=name, timestamp=when, value=value)
            for name, value in values.items()
        )

    async def _flush_points(self) -> None:
        """Write the queued points, one batch per tenant. Best effort: the agents read
        the ``metrics`` snapshot, so a telemetry store outage never blocks those writes."""
        pending, self._pending_points = self._pending_points, {}
        for tenant_id, points in pending.items():
            try:
                await telemetry_store.write_metric_points(tenant_id, points)
            except Exception:
                logger.warning("%d metric points for %s not stored", len(points), tenant_id, exc_info=True)

    async def _write_error_rate(self, tenant_id: str, svc: str, op: str) -> None:
        """Write the window's span count and throughput, and its error rate when it had spans.

        Throughput comes from the counters every instance adds to, so it's
        right however many ingest processes share the traffic (the old
        per-process arrival-rate estimate saw only its own share).
        """
        total, errors, complete = await self._sum_recent_counts(tenant_id, svc, op)
        if total == 0 and not complete:
            # Redis couldn't be read and this process has no counts: keep the last values.
            return
        now = datetime.now(timezone.utc)
        window_start_minute = current_minute_bucket() - AGGREGATE_WINDOW_BUCKETS
        window_minutes = max((now.timestamp() - window_start_minute * 60) / 60.0, 1.0)
        throughput = total / window_minutes
        if total == 0:
            await storage.record_metrics(svc, op, {
                "computed_span_count": 0.0, "computed_throughput_rpm": 0.0,
            })
            return
        rate = errors / total
        await storage.record_metrics(svc, op, {
            "computed_error_rate": rate,
            "computed_span_count": float(total),
            "computed_throughput_rpm": throughput,
        })
        await self._write_points(tenant_id, svc, op, now, {
            "computed_error_rate": rate, "computed_throughput_rpm": throughput,
        })

    async def _sum_recent_counts(self, tenant_id: str, svc: str, op: str) -> tuple[float, float, bool]:
        """(total, errors, complete) over the window: flushed minutes in Redis plus unflushed local
        ones. ``complete`` is False when a client is kept but Redis couldn't be read.

        Flushing pops a minute from the local store, so nothing is counted twice.
        """
        oldest = current_minute_bucket() - AGGREGATE_WINDOW_BUCKETS
        total, errors = error_counter_store.local_counts(tenant_id, svc, op, oldest)
        if not redis_client.configured:
            return total, errors, True
        if self._redis_stalled:
            return total, errors, False
        local_total, local_errors = total, errors
        prefix = f"errcount:{tenant_id}:{svc}:{op}:"
        try:
            async for raw in redis_client.client.scan_iter(match=f"{prefix}*", count=100):
                key_str = raw.decode() if isinstance(raw, bytes) else raw
                try:
                    bucket = int(key_str[len(prefix):])
                except ValueError:
                    continue
                if bucket < oldest:
                    continue
                fields = await redis_client.client.hgetall(key_str)
                total += float(fields.get("total", 0))
                errors += float(fields.get("errors", 0))
        except Exception as e:
            self._stalled(e)
            logger.warning(
                "Redis SCAN failed for error counts %s/%s/%s; using local counts only",
                tenant_id, svc, op, exc_info=True,
            )
            return local_total, local_errors, False
        return total, errors, True

    async def _merge_recent_buckets(
        self, tenant_id: str, svc: str, op: str,
    ) -> tuple[DDSketch | None, bool]:
        """Merge sketches for (tenant, svc, op) across instances and recent buckets, and whether
        that is complete: False when a client is kept but Redis couldn't be read.

        DDSketch.merge mutates ``self``, so we always merge into a FRESH
        sketch and never mutate stored ones (the current local bucket is
        still receiving writes from the ingest hot path).

        Local sketches cover every minute in the window this instance still
        holds: the current one, closed ones the flush hasn't moved yet, and
        ones whose flush is in progress. Merging only the current minute
        dropped the just-closed one for up to a flush interval.
        """
        if not redis_client.configured:
            return self._merge_local_only(tenant_id, svc, op), True
        if self._redis_stalled:
            return self._merge_local_only(tenant_id, svc, op), False

        pattern = _scan_pattern(tenant_id, svc, op)
        now_bucket = current_minute_bucket()
        oldest_acceptable = now_bucket - AGGREGATE_WINDOW_BUCKETS

        merged = DDSketch(relative_accuracy=DDSKETCH_ALPHA)
        merged_any = False

        try:
            async for raw in redis_client.client.scan_iter(
                match=pattern, count=100,
            ):
                key_str = raw.decode() if isinstance(raw, bytes) else raw
                parts = key_str.split(":")
                if len(parts) < 6:
                    continue
                try:
                    bucket = int(parts[-2])
                except ValueError:
                    continue
                if bucket < oldest_acceptable:
                    continue
                payload = await redis_client.client.get(key_str)
                sketch = _deserialize_sketch(payload)
                if sketch is None:
                    continue
                merged.merge(sketch)
                merged_any = True
        except Exception as e:
            self._stalled(e)
            logger.warning(
                "Redis SCAN failed for %s/%s/%s; falling back to local-only",
                tenant_id, svc, op, exc_info=True,
            )
            return self._merge_local_only(tenant_id, svc, op), False

        # Also merge this instance's unflushed minutes, each through a
        # serialize round-trip so we never mutate a sketch ingest is still
        # writing to.
        for local in sketch_store.local_sketches(tenant_id, svc, op, oldest_acceptable):
            copy = _deserialize_sketch(_serialize_sketch(local))
            if copy is not None:
                merged.merge(copy)
                merged_any = True

        return (merged if merged_any else None), True

    def _merge_local_only(
        self, tenant_id: str, svc: str, op: str,
    ) -> DDSketch | None:
        oldest_acceptable = current_minute_bucket() - AGGREGATE_WINDOW_BUCKETS
        candidates = sketch_store.local_sketches(tenant_id, svc, op, oldest_acceptable)
        if not candidates:
            return None
        merged = DDSketch(relative_accuracy=DDSKETCH_ALPHA)
        for s in candidates:
            copy = _deserialize_sketch(_serialize_sketch(s))
            if copy is not None:
                merged.merge(copy)
        return merged


sketch_aggregator = SketchAggregator()
