"""Cumulative OTLP sums and histograms, turned into what happened in each point's own interval.

The OpenTelemetry SDKs export cumulative points by default: each holds everything since the stream's start.
Ingest stores the difference from the stream's previous point instead, so a point means the same whatever
temporality the app sent (api/ingest_metrics.py). That needs each stream's last point, kept here:

    one request's cumulative points ──▶ CumulativeStreams.observe ──▶ per point: the state just before it
                                           │ Redis configured: one Lua script, one round trip (split ingest
                                           │   processes share it; AGENTTEL_ROLE=ingest runs two)
                                           │ no Redis: this process's memory (AGENTTEL_ROLE=all)
                                           ▼
                                        to_delta(last, before, point): a pure rule, the same for both stores

    outcome        stored
    baseline       nothing: a stream's first point, its first after STALE_AFTER without one, or after a reset
                   whose start moved back, whose bucket bounds changed, or whose counts fell
    late           nothing: older than the stream's last point
    resent         what the point gave the first time (worked out against the point before it)
    conflict       nothing: the stream's last time again, with other values (two writers on one stream)
    own_interval   the point's own values over [start, time): the app restarted after the last point
    delta          the differences from the last point over [last.time, time)
    untracked      nothing: no state to read (Redis failing, or this process's stream cap reached)

A stream is a tenant's metric from one resource (every attribute: each instance of a service is its own), one
instrumentation scope, one name, unit and kind, and one set of point attributes (the OpenTelemetry data model's
stream identity; the description is left out, as it isn't identifying). The first point of a stream is only its reference,
as the Collector's cumulativetodelta processor does with ``initial_value: drop``: ingest processes start at
different times and share one state, so none can tell a first point from one it missed.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from enum import Enum
from typing import Any, Literal

from agenttel_server.models.otlp import OtlpInstrumentationScope, OtlpKeyValue, OtlpResource
from agenttel_server.platform.redis_client import redis_client
from agenttel_server.platform.telemetry.sketches import (
    PER_INSTANCE_SKETCH_CAP,
    WARNING_DEDUP_WINDOW_SEC,
)

logger = logging.getLogger(__name__)

# A stream with no point for this long starts again from a reference. The OpenTelemetry Collector's
# cumulativetodelta processor's max_staleness default (collector-contrib, processor/cumulativetodeltaprocessor).
STALE_AFTER = timedelta(hours=1)
_STALE_AFTER_NANOS = int(STALE_AFTER.total_seconds()) * 1_000_000_000
# New streams past this many, in one process with no Redis, store nothing (the sketches' cap, under its own name).
PER_INSTANCE_STREAM_CAP = PER_INSTANCE_SKETCH_CAP
KEY_PREFIX = "agenttel:otlp:cumulative:"
_SWEEP_EVERY_SEC = 60.0

Kind = Literal["sum", "histogram"]


class Outcome(str, Enum):
    BASELINE = "baseline"
    LATE = "late"
    RESENT = "resent"
    CONFLICT = "conflict"
    OWN_INTERVAL = "own_interval"
    DELTA = "delta"
    UNTRACKED = "untracked"


@dataclass(frozen=True)
class StreamPoint:
    """One cumulative point, or one interval worked out from two: start and time in unix nanoseconds, and a
    sum's value, or a histogram's count, sum (None when the app sent none), bucket counts and bounds."""

    start: int
    time: int
    value: float | None = None
    count: int | None = None
    sum: float | None = None
    bucket_counts: tuple[int, ...] = ()
    explicit_bounds: tuple[float, ...] = ()

    @property
    def is_histogram(self) -> bool:
        return self.count is not None

    def to_blob(self) -> str:
        return json.dumps([self.start, self.time, self.value, self.count, self.sum,
                           list(self.bucket_counts), list(self.explicit_bounds)], separators=(",", ":"))

    @classmethod
    def from_blob(cls, blob: str) -> StreamPoint:
        start, at, value, count, total, buckets, bounds = json.loads(blob)
        return cls(start, at, value, count, total, tuple(buckets), tuple(bounds))


@dataclass(frozen=True)
class Delta:
    """What to store for one cumulative point: its outcome and, when there is one, the interval (its start,
    time and values)."""

    outcome: Outcome
    interval: StreamPoint | None = field(default=None)


def _typed(values: Sequence[OtlpKeyValue]) -> list[tuple[str, str]]:
    """Attributes sorted, each value with its type (an int 5 is not the string "5")."""
    return sorted((kv.key, json.dumps(kv.value.model_dump(exclude_none=True), sort_keys=True)) for kv in values)


def stream_id(
    tenant_id: str, resource: OtlpResource, scope: OtlpInstrumentationScope | None, metric_name: str, unit: str,
    kind: Kind, point_attributes: Sequence[OtlpKeyValue],
) -> str:
    """The stream a point belongs to, as a sha256 (see the module docstring)."""
    identity = [
        tenant_id, _typed(resource.attributes), scope.name if scope else "", scope.version if scope else "",
        metric_name, unit, kind, _typed(point_attributes),
    ]
    return hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()


def _known_start(point: StreamPoint) -> bool:
    """A start before the point's time. 0, or equal to the time, is an unknown start (the data model's "Resets
    and Gaps"); one after the time is no interval, so unknown too."""
    return 0 < point.start < point.time


def _fell(reference: StreamPoint, point: StreamPoint) -> bool:
    """Whether a counted value fell: a sum's value, a histogram's count or any bucket count. A histogram's sum
    isn't one: it falls when the app records negative values."""
    if point.is_histogram:
        return (point.count or 0) < (reference.count or 0) or any(
            now < then for now, then in zip(point.bucket_counts, reference.bucket_counts, strict=True)
        )
    return (point.value or 0.0) < (reference.value or 0.0)


def _difference(reference: StreamPoint, point: StreamPoint) -> StreamPoint:
    if point.is_histogram:
        return StreamPoint(
            start=reference.time, time=point.time, count=(point.count or 0) - (reference.count or 0),
            sum=point.sum - reference.sum if point.sum is not None and reference.sum is not None else None,
            bucket_counts=tuple(now - then for now, then in zip(point.bucket_counts, reference.bucket_counts, strict=True)),
            explicit_bounds=point.explicit_bounds,
        )
    return StreamPoint(start=reference.time, time=point.time, value=(point.value or 0.0) - (reference.value or 0.0))


def to_delta(last: StreamPoint | None, before: StreamPoint | None, point: StreamPoint) -> Delta:
    """What ``point`` says happened since the stream's ``last`` point (``before`` is the one before that, for a
    resend). Reads no clock: staleness is the points' own times, so every store decides alike."""
    reference = last
    if reference is None or point.time - reference.time > _STALE_AFTER_NANOS:
        return Delta(Outcome.BASELINE)
    if point.time < reference.time:
        return Delta(Outcome.LATE)
    if point.time == reference.time:
        if point == reference:
            return Delta(Outcome.RESENT, to_delta(before, None, point).interval)
        return Delta(Outcome.CONFLICT)
    if _known_start(point) and point.start != reference.start:
        if point.start >= reference.time:
            return Delta(Outcome.OWN_INTERVAL, point)
        return Delta(Outcome.BASELINE)
    if point.is_histogram and (
        point.explicit_bounds != reference.explicit_bounds or len(point.bucket_counts) != len(reference.bucket_counts)
    ):
        return Delta(Outcome.BASELINE)
    if _fell(reference, point):
        return Delta(Outcome.BASELINE)  # a reset with no start to tell, or a writer that counts down
    return Delta(Outcome.DELTA, _difference(reference, point))


# Item by item, in order: the stream's state just before it ({last, before}, "" for none), and, only when the
# point is after the last one, before = last and last = point, the key expiring STALE_AFTER later. Times come as
# zero-padded 20-digit strings, compared as strings (Lua's numbers are doubles, which can't hold nanoseconds);
# the points are blobs the script never reads. KEYS[i] is item i's stream; ARGV[1] the expiry in milliseconds,
# ARGV[2i] item i's time and ARGV[2i+1] its blob.
_OBSERVE = """
local out = {}
for i, key in ipairs(KEYS) do
  local at, blob = ARGV[2 * i], ARGV[2 * i + 1]
  local state = redis.call('HMGET', key, 't', 'l', 'b')
  local last_at, last, before = state[1], state[2], state[3]
  out[i] = {last or '', before or ''}
  if (not last_at) or at > last_at then
    if last then
      redis.call('HSET', key, 't', at, 'l', blob, 'b', last)
    else
      redis.call('HSET', key, 't', at, 'l', blob)
      redis.call('HDEL', key, 'b')
    end
    redis.call('PEXPIRE', key, ARGV[1])
  end
end
return out
"""

State = tuple[StreamPoint | None, StreamPoint | None]


class CumulativeStreams:
    """Each stream's last point and the one before it: in Redis when it's configured (read on each call), else
    in this process's memory."""

    def __init__(self) -> None:
        # stream key -> [last, before, monotonic time last updated]
        self._memory: dict[str, list[Any]] = {}
        self._swept_at = time.monotonic()
        self._last_warning_at: dict[tuple[str, str], float] = {}

    async def observe(self, tenant_id: str, items: Sequence[tuple[str, StreamPoint]]) -> list[Delta]:
        """One request's cumulative points, as (stream id, point), in time order within each stream."""
        if not items:
            return []
        if redis_client.configured:
            try:
                states = await self._redis_states(tenant_id, items)
            except Exception as exc:  # an error or no answer: no state, so nothing to store
                self._maybe_warn(
                    tenant_id, "redis",
                    "OTLP cumulative metric streams: Redis failed (%s): tenant=%s; this request's cumulative sum "
                    "and histogram points were not stored", type(exc).__name__, tenant_id,
                )
                return [Delta(Outcome.UNTRACKED)] * len(items)
        else:
            states = self._memory_states(tenant_id, items)
        deltas: list[Delta] = []
        seen: set[tuple[str, StreamPoint]] = set()
        for state, (sid, point) in zip(states, items, strict=True):
            if (sid, point) in seen:  # the same point twice in one request happened once: store it once
                deltas.append(Delta(Outcome.RESENT))
                continue
            seen.add((sid, point))
            deltas.append(Delta(Outcome.UNTRACKED) if state is None else to_delta(state[0], state[1], point))
        return deltas

    async def _redis_states(self, tenant_id: str, items: Sequence[tuple[str, StreamPoint]]) -> list[State | None]:
        keys = [f"{KEY_PREFIX}{tenant_id}:{sid}" for sid, _ in items]
        args: list[str] = [str(int(STALE_AFTER.total_seconds() * 1000))]
        for _, point in items:
            args += [f"{point.time:020d}", point.to_blob()]
        found = await redis_client.client.eval(_OBSERVE, len(keys), *keys, *args)
        return [
            (StreamPoint.from_blob(last) if last else None, StreamPoint.from_blob(before) if before else None)
            for last, before in found
        ]

    def _memory_states(self, tenant_id: str, items: Sequence[tuple[str, StreamPoint]]) -> list[State | None]:
        """As the Lua script does, with no await between a read and its write."""
        now = time.monotonic()
        if now - self._swept_at >= _SWEEP_EVERY_SEC:
            self._sweep(now)
        states: list[State | None] = []
        for sid, point in items:
            key = f"{tenant_id}:{sid}"
            entry = self._memory.get(key)
            if entry is not None and now - entry[2] > STALE_AFTER.total_seconds():
                del self._memory[key]
                entry = None
            if entry is None:
                if len(self._memory) >= PER_INSTANCE_STREAM_CAP:
                    self._maybe_warn(
                        tenant_id, "cap",
                        "OTLP cumulative metric streams: this process keeps %d, its cap: tenant=%s; new streams' "
                        "points are not stored until old ones expire", PER_INSTANCE_STREAM_CAP, tenant_id,
                    )
                    states.append(None)
                    continue
                entry = self._memory[key] = [None, None, now]
            last, before = entry[0], entry[1]
            states.append((last, before))
            if last is None or point.time > last.time:
                entry[0], entry[1], entry[2] = point, last, now
        return states

    def _sweep(self, now: float) -> None:
        self._swept_at = now
        stale = [key for key, entry in self._memory.items() if now - entry[2] > STALE_AFTER.total_seconds()]
        for key in stale:
            del self._memory[key]

    def _maybe_warn(self, tenant_id: str, reason: str, message: str, *args: object) -> None:
        """One warning per tenant and reason per WARNING_DEDUP_WINDOW_SEC, as SketchStore._maybe_warn dedups."""
        now = time.monotonic()
        last = self._last_warning_at.get((tenant_id, reason))
        if last is not None and now - last < WARNING_DEDUP_WINDOW_SEC:
            return
        self._last_warning_at[(tenant_id, reason)] = now
        logger.warning(message, *args)

    def clear(self) -> None:
        """Forget every stream and warning in this process (tests)."""
        self._memory.clear()
        self._last_warning_at.clear()


cumulative_streams = CumulativeStreams()

