"""Streaming aggregator — flushes local DDSketches and error counters to Redis
and writes cross-instance percentile and error-rate metrics to storage.

Two background loops (registered in main.lifespan when slo_streaming_p99_enabled
or slo_streaming_error_rate_enabled is True; each flag gates its own part):

* `flush_loop`: every FLUSH_INTERVAL_SEC, pops closed minute-buckets out of
  SketchStore and writes each one to a per-instance Redis key
  ``sketch2:{tenant}:{svc}:{op}:{bucket}:{instance_id}``. Per-instance keys
  avoid cross-instance write races without Lua. A write and a pass's reads
  take turns, so a pass finds each minute in local memory or in Redis, never
  in both. A failed write keeps the minute for the next flush, and spans that
  arrive late for a minute already flushed are merged into the stored sketch
  rather than overwriting it.

* `aggregate_loop`: every AGGREGATE_INTERVAL_SEC, SCANs the sketch and counter
  keys once, reads those of the last AGGREGATE_WINDOW_BUCKETS minutes in
  batches, and merges them per (tenant, svc, op) across instances. It computes
  p50/p95/p99, upserts those to the metrics table and writes them as metric
  points to the telemetry store.

Error counters (``error_counters.py``) ride the same loops: closed minutes go to
``errcount2:{tenant}:{svc}:{op}:{bucket}`` with HINCRBYFLOAT (weighted; one shared hash per key,
so instances sum), and the aggregate pass writes ``computed_error_rate`` =
errors / total over the same window, skipping operations with no spans in it,
and ``computed_span_count`` = total (0 when the window is empty), which the SLO
agent uses as its sample size.

Names in keys: a process that ingests nothing learns the operations from these
keys alone, so a name must come back out of its key exactly as it went in. Each
tenant, service and operation is one percent-encoded part (``_key_part``): a name
such as ``GET /users/:id`` or ``GET /products/[id]`` has no ':' left to split on.

Upgrades: a version before that wrote plain names under ``sketch:`` and
``errcount:``, and those keys live for REDIS_KEY_TTL_SEC. They are still read when
no name in them has a ':', so live numbers don't dip after an upgrade; the rest
can't be told apart, and are skipped. The new prefixes keep a process of that
version, still running, from taking an encoded name for an operation: until it
stops, it counts only what processes of its own version wrote. A process writes
each minute under one prefix, so nothing is counted twice.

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
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, unquote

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


# The first part of a key, and of one an older version wrote with plain names in it (module docstring).
SKETCH_PREFIX = "sketch2"
COUNTER_PREFIX = "errcount2"
OLD_SKETCH_PREFIX = "sketch"
OLD_COUNTER_PREFIX = "errcount"
# Parts in each prefix's keys: prefix, tenant, service, operation, minute and, for a sketch, instance.
_KEY_PARTS = {SKETCH_PREFIX: 6, OLD_SKETCH_PREFIX: 6, COUNTER_PREFIX: 5, OLD_COUNTER_PREFIX: 5}

SCAN_COUNT = 1000  # keys Redis looks at per SCAN call
READ_BATCH = 50  # keys read per round trip, and sketches merged before other work on the event loop gets a turn

OperationId = tuple[str, str, str]  # tenant, service, operation


def _key_part(name: str) -> str:
    """A name as one part of a key: percent-encoded, so it has no ':' to split on and no glob character."""
    return quote(name, safe="", errors="surrogatepass")


def _name(key_part: str) -> str:
    """The name ``_key_part`` encoded."""
    return unquote(key_part, errors="surrogatepass")


def _redis_key(key: SketchKey) -> str:
    """One sketch per (tenant, svc, op, minute) and instance."""
    return ":".join((SKETCH_PREFIX, *_operation_parts(key), str(key.bucket), _key_part(_instance_id)))


def _counter_key(key: SketchKey) -> str:
    """One hash per (tenant, svc, op, minute), shared by all instances."""
    return ":".join((COUNTER_PREFIX, *_operation_parts(key), str(key.bucket)))


def _operation_parts(key: SketchKey) -> tuple[str, str, str]:
    return _key_part(key.tenant_id), _key_part(key.service_name), _key_part(key.operation_name)


def _parse_key(key: str) -> tuple[OperationId, int] | None:
    """The operation and minute a key holds, or None when it isn't a sketch's or a counter's, or
    when it's an older version's with a ':' in a name, whose parts can't be told apart."""
    prefix, *parts = key.split(":")
    if len(parts) + 1 != _KEY_PARTS.get(prefix):
        return None
    tenant_id, svc, op, bucket = parts[:4]
    try:
        if prefix in (SKETCH_PREFIX, COUNTER_PREFIX):
            return (_name(tenant_id), _name(svc), _name(op)), int(bucket)
        return (tenant_id, svc, op), int(bucket)
    except ValueError:
        return None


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


@dataclass
class _Recent:
    """One operation's spans over the window, from every instance."""

    total: float = 0.0  # weighted, as the counters are
    errors: float = 0.0
    sketch: DDSketch | None = None
    unread: bool = False  # Redis, or a key of its own, couldn't be read: nothing counted needn't mean no spans

    def add_counts(self, total: float, errors: float) -> None:
        self.total += total
        self.errors += errors

    def add_sketch(self, sketch: DDSketch) -> None:
        """Merge a sketch in. ``sketch`` is only read: it may be one ingest is still writing to."""
        merged = DDSketch(relative_accuracy=DDSKETCH_ALPHA) if self.sketch is None else self.sketch
        merged.merge(sketch)  # raises for a sketch of another accuracy, before changing anything
        self.sketch = merged

    def add_stored_counts(self, fields: dict[bytes, bytes]) -> None:
        self.add_counts(float(fields.get(b"total", 0)), float(fields.get(b"errors", 0)))

    def add_stored_sketch(self, payload: bytes | None) -> None:
        if payload is None:  # expired since the SCAN
            return
        sketch = _deserialize_sketch(payload)
        if sketch is None:
            raise ValueError("not a sketch")
        self.add_sketch(sketch)


@dataclass
class _Window:
    """What one pass read: every known operation, with nothing counted for one that has had no spans since.

    Its requests a minute are what it counted over the time that covers, from ``start`` to ``counted_end``:

        this process holds counts for the running minute ──▶ it ingests (role all): its running
                                                             minute counts, up to now
        it holds none (a worker reading Redis, where ──────▶ the closed minutes only, up to the
        ingest processes flush only closed minutes)          running minute's start

    Counting the running minute's time without its requests read the rate up to a sixth low. A
    worker that also ingests beside other ingest processes holds only its own share of the running
    minute, so its rate can still read a little low until that minute closes.
    """

    operations: dict[OperationId, _Recent]
    start: datetime
    end: datetime  # when it was read, the time its values are written at
    counted_end: datetime
    complete: bool  # False when a client is kept but Redis couldn't be read: only this process's own operations

    @property
    def minutes(self) -> float:
        return max((self.counted_end - self.start).total_seconds() / 60.0, 1.0)


def _batches(items: list[tuple[str, OperationId]]) -> Iterator[list[tuple[str, OperationId]]]:
    for i in range(0, len(items), READ_BATCH):
        yield items[i:i + READ_BATCH]


class SketchAggregator:
    """Owns the two background loops described in the module docstring.

    Redis down or not answering (a client is kept, but Redis refuses, or times out):

        flush      the first connection error or timeout ends that flush; what wasn't written stays
                   local for the next one, up to LOCAL_UNFLUSHED_DROP_MIN minutes, then is dropped
        aggregate  the first one ends the pass's Redis reads, so a Redis that never answers costs one
                   timeout a pass, not one per operation. An operation with local data is written from
                   it; one with none keeps its last values (an ingest-free worker has none, and 0
                   would read as no traffic)
    """

    def __init__(self) -> None:
        # Held while a minute moves from local memory to Redis, and while a pass reads both, so
        # the pass finds each minute in exactly one of them.
        self._moving = asyncio.Lock()
        self._baselines_written_at: float | None = None  # monotonic
        self._baselines_complete = False  # written for every operation then, not just this process's own
        # Server-computed metric points queued during a pass, per tenant (_flush_points).
        self._pending_points: dict[str, list[MetricPoint]] = {}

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
            if redis_client.configured:
                await self._flush_sketches(now_bucket)
                await self._flush_counters(now_bucket)
        except _STALLS as e:
            # Redis refused or didn't answer: the rest would wait as long each. Next flush.
            logger.warning("Redis not answering (%s); sketches and counters wait for the next flush", e)
        finally:
            # Whatever wasn't written (no client, a failed or a skipped write) is kept for the next
            # flush, and a pass still counts it, but only for so long: bound local memory.
            self._drop_stale(now_bucket)

    def _drop_stale(self, now_bucket: int) -> None:
        dropped = 0
        for store in (sketch_store, error_counter_store):
            for key in store.closed_buckets(now_bucket):
                if (now_bucket - key.bucket) > LOCAL_UNFLUSHED_DROP_MIN:
                    store.pop(key)
                    dropped += 1
        if dropped:
            logger.warning(
                "Redis unavailable; dropped %d stale local closed buckets",
                dropped,
            )

    async def _flush_sketches(self, now_bucket: int) -> None:
        start = time.monotonic()
        closed = sketch_store.closed_buckets(now_bucket)
        if not closed:
            return

        flushed = 0
        for key in closed:
            # A write at a time: with Redis timing out, a pass waits for one, not for all of them.
            async with self._moving:
                flushed += await self._flush_sketch(key)

        duration = time.monotonic() - start
        logger.info("sketch flush: wrote %d sketches in %.2fs", flushed, duration)

    async def _flush_sketch(self, key: SketchKey) -> bool:
        """Move one closed minute to Redis. A failed write puts it back for the next flush, and
        raises when it was a connection error or a timeout, which ends this one."""
        sketch = sketch_store.take_for_flush(key)
        if sketch is None:
            return False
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
        except _STALLS:
            raise
        except Exception:
            logger.warning("Failed to flush sketch %s", key, exc_info=True)
        finally:
            sketch_store.finish_flush(key, ok)
        return ok

    async def _flush_counters(self, now_bucket: int) -> None:
        closed = error_counter_store.closed_buckets(now_bucket)
        if not closed:
            return
        async with self._moving:
            await self._move_counters(closed)

    async def _move_counters(self, closed: list[SketchKey]) -> None:
        """Add closed minutes to Redis in one round trip. One that isn't written is put back for the next flush."""
        taken = []
        for key in closed:
            counts = error_counter_store.take_for_flush(key)
            if counts is not None:
                taken.append((key, counts))
        if not taken:
            return
        written: set[SketchKey] = set()
        try:
            pipe = redis_client.client.pipeline(transaction=False)
            for key, (total, errors) in taken:
                redis_key = _counter_key(key)
                pipe.hincrbyfloat(redis_key, "total", total)
                pipe.hincrbyfloat(redis_key, "errors", errors)
                pipe.expire(redis_key, REDIS_KEY_TTL_SEC)
            # An error comes back as its own key's reply. Raising it would put back the minutes
            # Redis has added as well, and the next flush would add them again.
            replies = await pipe.execute(raise_on_error=False)
            failed: list[tuple[SketchKey, Exception]] = []
            for (key, _), total_reply in zip(taken, replies[::3], strict=True):
                if isinstance(total_reply, Exception):
                    failed.append((key, total_reply))
                else:
                    written.add(key)
            if failed:
                logger.warning("Failed to flush %d error counters, %s among them: %s", len(failed), *failed[0])
        except Exception:
            logger.warning("Failed to flush %d error counters", len(taken), exc_info=True)
        finally:
            for key, _ in taken:
                error_counter_store.finish_flush(key, key in written)

    async def _aggregate_once(self) -> None:
        # Each operation is written under its own tenant; put the caller's
        # tenant back afterwards so a direct call doesn't leak the last one.
        caller_tenant = get_tenant_id()
        try:
            with prometheus.background_pass("aggregate"):
                await self._aggregate_all()
        finally:
            set_tenant_id(caller_tenant)

    async def _aggregate_all(self) -> None:
        start = time.monotonic()
        window = await self._read_window()
        baselines_due = (
            self._baselines_written_at is None
            or start - self._baselines_written_at >= BASELINE_INTERVAL_SEC
            or (window.complete and not self._baselines_complete)
        )
        processed = 0
        for operation, recent in window.operations.items():
            tenant_id, svc, op = operation
            try:
                # storage.record_metrics reads the tenant from the ContextVar. Set
                # it per write so each merged metric lands under the right tenant.
                set_tenant_id(tenant_id)
                if settings.slo_streaming_error_rate_enabled:
                    await self._write_error_rate(tenant_id, svc, op, recent, window)
                if settings.slo_streaming_p99_enabled:
                    await self._write_latency(tenant_id, svc, op, recent, window)
                processed += 1
            except Exception:
                logger.exception(
                    "sketch aggregate failed for %s/%s/%s", tenant_id, svc, op,
                )

        if baselines_due:
            # After the live values, and in their own try per tenant: a telemetry
            # store outage skips only the baselines.
            await self._write_all_baselines(set(window.operations))
            self._baselines_written_at = start
            self._baselines_complete = window.complete
        await self._flush_points()
        duration = time.monotonic() - start
        logger.info(
            "sketch aggregate: processed %d (tenant,svc,op) in %.2fs",
            processed, duration,
        )

    async def _write_all_baselines(self, tuples: set[OperationId]) -> None:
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

    async def _write_error_rate(
        self, tenant_id: str, svc: str, op: str, recent: _Recent, window: _Window,
    ) -> None:
        """Write the window's span count and throughput, and its error rate when it had spans.

        The throughput is the span count over the time the window counted (``_Window``).

        Throughput comes from the counters every instance adds to, so it's
        right however many ingest processes share the traffic (the old
        per-process arrival-rate estimate saw only its own share).
        """
        if recent.total == 0:
            if recent.unread:
                return
            await storage.record_metrics(svc, op, {
                "computed_span_count": 0.0, "computed_throughput_rpm": 0.0,
            })
            return
        rate = recent.errors / recent.total
        throughput = recent.total / window.minutes
        await storage.record_metrics(svc, op, {
            "computed_error_rate": rate,
            "computed_span_count": recent.total,
            "computed_throughput_rpm": throughput,
        })
        await self._write_points(tenant_id, svc, op, window.end, {
            "computed_error_rate": rate, "computed_throughput_rpm": throughput,
        })

    async def _write_latency(
        self, tenant_id: str, svc: str, op: str, recent: _Recent, window: _Window,
    ) -> None:
        """Write the window's p50, p95 and p99.

        With no spans in it, writes 0, which readers of the operation metrics treat as
        absent (prefer_server), and no metric points.
        """
        if recent.sketch is None and recent.unread:
            return
        values = {
            f"computed_latency_{name}_ms": float(recent.sketch.get_quantile_value(q)) if recent.sketch else 0.0
            for name, q in (("p50", 0.5), ("p95", 0.95), ("p99", 0.99))
        }
        await storage.record_metrics(svc, op, values)
        if recent.sketch:
            await self._write_points(tenant_id, svc, op, window.end, values)

    async def _read_window(self) -> _Window:
        """Every operation's last AGGREGATE_WINDOW_BUCKETS minutes and the current one, each minute counted once.

            Redis: minutes every instance has flushed ──┐
                                                        ├──▶ {operation: _Recent}
            local: minutes this one hasn't flushed ─────┘

        An operation known only from minutes too old to count is in it with nothing
        counted, so its last values don't stand. When Redis can't be read, only this
        instance's own minutes count, and an operation it has none of keeps its last values:
        not knowing is no reason to write 0 over them. One key that can't be read costs only
        its own operation that key's minute, and for the same reason is never written as 0.
        """
        async with self._moving:
            current = current_minute_bucket()
            oldest = current - AGGREGATE_WINDOW_BUCKETS
            operations: dict[OperationId, _Recent] = {}
            complete = True
            if redis_client.configured:
                try:
                    operations = await self._read_redis(oldest)
                except Exception:
                    complete = False
                    logger.warning("Redis read failed; using only this process's own minutes", exc_info=True)
            for operation in sketch_store.active_keys() | error_counter_store.active_keys():
                operations.setdefault(operation, _Recent(unread=not complete))
            for operation, (total, errors) in error_counter_store.counts_by_operation(oldest).items():
                operations[operation].add_counts(total, errors)
            local = [(op, s) for op, found in sketch_store.sketches_by_operation(oldest).items() for s in found]
            for i, (operation, sketch) in enumerate(local, 1):
                operations[operation].add_sketch(sketch)
                if i % READ_BATCH == 0:
                    await asyncio.sleep(0)
            end = datetime.now(timezone.utc)
            holds_running_minute = bool(error_counter_store.counts_by_operation(current))
            return _Window(
                operations,
                start=datetime.fromtimestamp(oldest * 60, timezone.utc),
                end=end,
                counted_end=end if holds_running_minute else datetime.fromtimestamp(current * 60, timezone.utc),
                complete=complete,
            )

    async def _read_redis(self, oldest: int) -> dict[OperationId, _Recent]:
        """The operations with any key in Redis, with the minutes from ``oldest`` on added up.

        The keys are found by one SCAN per kind and read READ_BATCH at a time, so a pass costs
        as much as there are keys, not as much as there are keys for each operation.
        """
        client = redis_client.client
        operations: dict[OperationId, _Recent] = {}

        # Each pattern finds an older version's keys as well (OLD_COUNTER_PREFIX, OLD_SKETCH_PREFIX).
        async def recent_keys(pattern: str) -> list[tuple[str, OperationId]]:
            found: dict[str, OperationId] = {}  # by key: a SCAN may return one twice
            async for key in client.scan_iter(match=pattern, count=SCAN_COUNT):
                parsed = _parse_key(key)
                if parsed is None:
                    continue
                operation, bucket = parsed
                operations.setdefault(operation, _Recent())
                if bucket >= oldest:
                    found[key] = operation
            return list(found.items())

        unread: list[tuple[str, Exception]] = []
        for pattern, command, add in (
            ("errcount*", "HGETALL", _Recent.add_stored_counts),
            ("sketch*", "GET", _Recent.add_stored_sketch),
        ):
            for batch in _batches(await recent_keys(pattern)):
                pipe = client.pipeline(transaction=False)
                for key, _ in batch:
                    # As bytes: text that isn't UTF-8 would fail the whole batch as it's decoded.
                    pipe.execute_command(command, key, NEVER_DECODE=True)
                # An error comes back as its own key's reply; only losing Redis itself raises.
                for (key, operation), reply in zip(batch, await pipe.execute(raise_on_error=False), strict=True):
                    try:
                        if isinstance(reply, Exception):
                            raise reply
                        add(operations[operation], reply)
                    except Exception as e:
                        operations[operation].unread = True
                        unread.append((key, e))
        if unread:
            logger.warning("%d keys in Redis can't be read, so aren't counted, %s among them: %s", len(unread), *unread[0])
        return operations


sketch_aggregator = SketchAggregator()
