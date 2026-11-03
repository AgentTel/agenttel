"""The SLI series time rule every store shares.

    requested (start, end, step)
            │
            ▼
    resolution = 1 minute if start is within the last 7 days (or the store's minute
                 retention, if shorter), else 1 hour
    step       = requested step rounded up to a multiple of the resolution
    start      = floored to a multiple of the step since the Unix epoch (UTC)
            │
            ▼
    buckets [start, start + step), …, up to the last one that begins before end

A span belongs to the series when its time, floored to the resolution, is in
[start, end); it lands in the bucket whose range holds that floored time.
Flooring to the resolution first is what lets a store answer from minute or
hourly rollups and still agree exactly with a store that reads raw spans.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from agenttel_server.models.telemetry_store import OperationKey, SliBucket, SliSeries
from agenttel_server.platform.telemetry_store import histogram
from agenttel_server.platform.telemetry_store.base import MAX_BUCKETS_PER_KEY, TelemetryRequestError

MINUTE = timedelta(minutes=1)
HOUR = timedelta(hours=1)
MINUTE_HORIZON = timedelta(days=7)
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def to_utc(value: datetime) -> datetime:
    """``value`` as an aware UTC datetime (naive values are taken as UTC)."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def parse_time(value: str) -> datetime:
    """An ISO-8601 timestamp as stored in the Postgres text columns, as UTC."""
    return to_utc(datetime.fromisoformat(value.replace("Z", "+00:00")))


def floor_to(value: datetime, step: timedelta) -> datetime:
    """``value`` floored to a multiple of ``step`` since the Unix epoch."""
    seconds = step.total_seconds()
    elapsed = (to_utc(value) - _EPOCH).total_seconds()
    return _EPOCH + timedelta(seconds=math.floor(elapsed / seconds) * seconds)


def ceil_to(value: datetime, step: timedelta) -> datetime:
    """``value`` rounded up to a multiple of ``step`` since the Unix epoch."""
    floored = floor_to(value, step)
    return floored if floored == to_utc(value) else floored + step


@dataclass(frozen=True)
class SeriesPlan:
    """The buckets one ``sli_series`` call returns."""

    start: datetime  # aligned to ``step``
    end: datetime  # exclusive
    step: timedelta
    resolution: timedelta

    def bucket_starts(self) -> list[datetime]:
        starts = []
        current = self.start
        while current < self.end:
            starts.append(current)
            current += self.step
        return starts

    def bucket_of(self, when: datetime) -> datetime | None:
        """The bucket a span at ``when`` counts in, or None when it's outside the series."""
        floored = floor_to(when, self.resolution)
        if floored < self.start or floored >= self.end:
            return None
        return floor_to(floored, self.step)


def plan_inside(start: datetime, end: datetime, *, minutes_from: datetime | None = None) -> list[SeriesPlan]:
    """The buckets lying wholly inside [start, end), for reading a correction window: whole
    minutes while the store holds minutes, whole hours before that. A bucket only partly
    inside is left out, so what comes back is never from outside the span.

        start ─▶ │ part hour │ whole hours … │ part hour │ whole minutes … │ part minute │ ◀─ end
                    left out      hours         left out       minutes         left out
                                                    ▲ minutes_from: None means minutes are always held
    """
    start, end = to_utc(start), to_utc(end)
    plans: list[SeriesPlan] = []
    minutes_start = ceil_to(start, MINUTE)
    if minutes_from is not None and start < to_utc(minutes_from):
        held = to_utc(minutes_from)
        hours_start, hours_end = ceil_to(start, HOUR), min(floor_to(end, HOUR), floor_to(held, HOUR))
        if hours_start < hours_end:
            plans.append(SeriesPlan(start=hours_start, end=hours_end, step=HOUR, resolution=HOUR))
        minutes_start = ceil_to(held, MINUTE)
    minutes_end = floor_to(end, MINUTE)
    if minutes_start < minutes_end:
        plans.append(SeriesPlan(start=minutes_start, end=minutes_end, step=MINUTE, resolution=MINUTE))
    return plans


def resolution_for(start: datetime, now: datetime, minute_horizon: timedelta = MINUTE_HORIZON) -> timedelta:
    """Minutes for a start within ``minute_horizon`` of now, else hours."""
    return MINUTE if to_utc(start) >= to_utc(now) - minute_horizon else HOUR


def plan_series(
    start: datetime, end: datetime, step: timedelta, *, now: datetime | None = None,
    minute_horizon: timedelta = MINUTE_HORIZON,
) -> SeriesPlan:
    """Apply the resolution rule. Raises ValueError for an empty or oversized series.

    ``minute_horizon``: how far back minute data reaches (a store keeping minute rollups
    for less than 7 days passes its retention, so older ranges read the hourly ones).
    """
    start, end = to_utc(start), to_utc(end)
    if end <= start:
        raise TelemetryRequestError("end must be after start")
    if step <= timedelta(0):
        raise TelemetryRequestError("step must be positive")
    now = to_utc(now) if now else datetime.now(timezone.utc)
    resolution = resolution_for(start, now, minute_horizon)
    step = resolution * math.ceil(step / resolution)
    aligned = floor_to(start, step)
    if math.ceil((end - aligned) / step) > MAX_BUCKETS_PER_KEY:
        raise TelemetryRequestError(
            f"series would have more than {MAX_BUCKETS_PER_KEY} buckets; use a larger step",
        )
    return SeriesPlan(start=aligned, end=end, step=step, resolution=resolution)


@dataclass
class SliCell:
    """What a store collected for one (service, operation, bucket)."""

    total: float = 0.0
    errors: float = 0.0
    latency: dict[int, float] = field(default_factory=dict)  # histogram bucket -> weight


CellKey = tuple[str, str, datetime]  # (service, operation, bucket start)


def assemble_series(
    plan: SeriesPlan,
    keys: Sequence[OperationKey],
    cells: Mapping[CellKey, SliCell],
    *,
    with_p50: bool = False,
    with_latency: bool = False,
    with_p99: bool = True,
) -> dict[OperationKey, SliSeries]:
    """Dense series for every key from per-operation cells.

    A key with ``operation_name=None`` sums every operation of its service.
    """
    by_service: dict[str, list[CellKey]] = {}
    for cell_key in cells:
        by_service.setdefault(cell_key[0], []).append(cell_key)

    result: dict[OperationKey, SliSeries] = {}
    for key in keys:
        per_bucket: dict[datetime, list[SliCell]] = {}
        for service, operation, bucket in by_service.get(key.service_name, []):
            if key.operation_name is None or operation == key.operation_name:
                per_bucket.setdefault(bucket, []).append(cells[(service, operation, bucket)])
        buckets = []
        for bucket_start in plan.bucket_starts():
            parts = per_bucket.get(bucket_start, [])
            total = sum(p.total for p in parts)
            latency = histogram.merge(p.latency for p in parts)
            buckets.append(SliBucket(
                start=bucket_start,
                total=total,
                errors=sum(p.errors for p in parts),
                latency_p99_ms=histogram.quantile(latency, 0.99) if with_p99 and total > 0 else None,
                latency_p50_ms=(
                    histogram.quantile(latency, 0.5) if with_p50 and total > 0 else None
                ),
                latency=latency if with_latency else None,
            ))
        result[key] = SliSeries(key=key, step=plan.step, resolution=plan.resolution, buckets=buckets)
    return result


def join_inside(
    keys: Sequence[OperationKey], parts: Sequence[Mapping[OperationKey, SliSeries]],
) -> dict[OperationKey, list[SliBucket]]:
    """``sli_inside``'s answer from one series per plan: each key's buckets with requests, oldest first."""
    return {
        key: [bucket for part in parts if key in part for bucket in part[key].buckets if bucket.total > 0]
        for key in keys
    }


def last_by_key(
    keys: Sequence[OperationKey], lasts: Mapping[tuple[str, str], datetime],
) -> dict[OperationKey, datetime | None]:
    """``sli_last_bucket``'s answer from each (service, operation)'s last bucket:
    ``operation_name=None`` takes its service's latest, a key with no requests None."""
    return {
        key: max(
            (
                last for (service, operation), last in lasts.items()
                if service == key.service_name and (key.operation_name is None or operation == key.operation_name)
            ),
            default=None,
        )
        for key in keys
    }


def first_by_key(
    keys: Sequence[OperationKey], firsts: Mapping[tuple[str, str], datetime],
) -> dict[OperationKey, datetime | None]:
    """``sli_first_request``'s answer from each (service, operation)'s first bucket:
    ``operation_name=None`` takes its service's earliest, a key with no requests None."""
    return {
        key: min(
            (
                first for (service, operation), first in firsts.items()
                if service == key.service_name and (key.operation_name is None or operation == key.operation_name)
            ),
            default=None,
        )
        for key in keys
    }


def split_keys(keys: Sequence[OperationKey]) -> tuple[list[str], list[str], list[str]]:
    """(services, services read whole, operations named), for a store to read only what ``keys``
    ask for. An operation named for one service may come back for another in the call, and
    ``assemble_series`` leaves it out."""
    return (
        sorted({k.service_name for k in keys}),
        sorted({k.service_name for k in keys if k.operation_name is None}),
        sorted({k.operation_name for k in keys if k.operation_name is not None}),
    )


@dataclass(frozen=True)
class WindowPlan:
    """The single bucket one ``sli_window`` call returns for each key."""

    start: datetime  # requested start floored to the resolution, or the retention horizon if later
    end: datetime  # exclusive
    resolution: timedelta

    def contains(self, when: datetime) -> bool:
        """Whether a span at ``when`` counts: its time floored to the resolution is in [start, end)."""
        return self.start <= floor_to(when, self.resolution) < self.end


def plan_window(
    start: datetime, end: datetime, *, now: datetime | None = None, horizon: datetime | None = None,
    minute_horizon: timedelta = MINUTE_HORIZON, store_start: datetime | None = None,
) -> WindowPlan:
    """Apply the resolution rule to a window, starting no earlier than the store can answer.

    ``horizon``: the oldest time retention still keeps (data older is gone or going).
    ``store_start``: when the store began holding telemetry; nothing exists before it, so
    the bucket it falls in is complete.
    """
    start, end = to_utc(start), to_utc(end)
    if end <= start:
        raise TelemetryRequestError("end must be after start")
    now = to_utc(now) if now else datetime.now(timezone.utc)
    resolution = resolution_for(start, now, minute_horizon)
    covered = floor_to(start, resolution)
    if horizon is not None:
        # The first whole minute (or hour) the store still holds completely.
        covered = max(covered, ceil_to(horizon, resolution))
    if store_start is not None:
        covered = max(covered, floor_to(store_start, resolution))
    return WindowPlan(start=min(covered, end), end=end, resolution=resolution)


def assemble_window(
    plan: WindowPlan,
    keys: Sequence[OperationKey],
    cells: Mapping[tuple[str, str], SliCell],
    *,
    with_p50: bool = False,
    with_latency: bool = False,
    with_p99: bool = True,
) -> dict[OperationKey, SliBucket]:
    """One bucket per key from per-operation cells; ``operation_name=None`` sums the service."""
    result: dict[OperationKey, SliBucket] = {}
    for key in keys:
        parts = [
            cell for (service, operation), cell in cells.items()
            if service == key.service_name and (key.operation_name is None or operation == key.operation_name)
        ]
        total = sum(p.total for p in parts)
        latency = histogram.merge(p.latency for p in parts)
        result[key] = SliBucket(
            start=plan.start,
            total=total,
            errors=sum(p.errors for p in parts),
            latency_p99_ms=histogram.quantile(latency, 0.99) if with_p99 and total > 0 else None,
            latency_p50_ms=histogram.quantile(latency, 0.5) if with_p50 and total > 0 else None,
            latency=latency if with_latency else None,
        )
    return result
