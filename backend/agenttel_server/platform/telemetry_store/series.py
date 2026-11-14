"""The SLI series time rule every store shares.

    requested (start, end, step), and the caller's now
            │
            ▼
    resolution = 1 minute if start is within 7 days of now (or the store's minute
                 retention, if shorter), else 1 hour; or the one the caller pins
    step       = requested step rounded up to a multiple of the resolution
    start      = floored to a multiple of the step since the Unix epoch (UTC)
            │
            ▼
    buckets [start, start + step), …, up to the last one that begins before end

A span belongs to the series when its time, floored to the resolution, is in
[start, end); it lands in the bucket whose range holds that floored time.
Flooring to the resolution first is what lets a store answer from minute or
hourly rollups and still agree exactly with a store that reads raw spans.

A pinned resolution reads one of a chart's buckets as the chart read it. Planned by its own
start the bucket can read otherwise: the 7-day chart's first bucket starts up to an hour
before 7 days back, so alone it reads whole hours, and on a store keeping 7 days those start
at the next whole hour, past the minutes the chart counted. Over whole hours, minutes and
hours count the same spans: floor(t, 1 min) and floor(t, 1 h) are in [a, b) together when a
and b are on the hour.

One read sees one clock: a store plans the resolution, its retention horizon and the
entry lookback against the ``now`` the caller built its range from (``present``), never
against its own clock read a moment later. "The last 7 days" starts exactly 7 days
before now: against a clock a few microseconds on, that start was past the minute
horizon, and the window was read in whole hours, from up to 59 minutes before it (or,
where retention keeps exactly 7 days, from the next whole hour, leaving up to 59
minutes of it out).

What an SLI counts, the same on every read of a key:

    the key has a deciding span since entry_cutoff ──▶ only its entry spans count
    it has none ───────────────────────────────────▶ all its spans count (a person's SLO on a call
                                                     out, a scheduled job's own operation, a worker
                                                     or a web frontend that serves nothing)

A deciding span is a SERVER, CONSUMER or unknown kind (models.service.is_deciding_span). An entry
span is one of those or an INTERNAL root, as a scheduled job's run (is_entry_span): it counts beside
what a key served, but never decides, since lost context or a background thread leaves a span with
no parent too. Whether a key has a deciding span doesn't depend on the range being read, so a
5-minute read holding only call-out spans can't count what the 30-day read leaves out. A key with
``operation_name=None`` asks the same of its whole service. Spans whose kind a store can't tell
(ClickHouse rollup rows from before migration 0004) count as entry spans, as an unknown kind does,
and never decide.
"""

from __future__ import annotations

import math
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from agenttel_server.models.telemetry_store import OperationKey, SliBucket, SliSeries, SliSet
from agenttel_server.platform.telemetry_store import histogram
from agenttel_server.platform.telemetry_store.base import MAX_BUCKETS_PER_KEY, TelemetryRequestError

MINUTE = timedelta(minutes=1)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
# What a series can be read at: every store keeps (or computes) minute and hourly buckets, no others.
RESOLUTIONS = (MINUTE, HOUR)
MINUTE_HORIZON = timedelta(days=7)
# How far back a key's deciding spans are looked for: the longest window an SLO can be created with.
ENTRY_LOOKBACK = timedelta(days=90)
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def to_utc(value: datetime) -> datetime:
    """``value`` as an aware UTC datetime (naive values are taken as UTC)."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def present(now: datetime | None) -> datetime:
    """The time a read plans against: the caller's ``now``, else the clock, read once for the read."""
    return to_utc(now) if now is not None else datetime.now(timezone.utc)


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


def entry_cutoff(now: datetime, horizon: datetime | None = None) -> datetime:
    """The oldest time a deciding span says what a key counts. Anchored on now, never on a read's
    range, so every read agrees; never before what retention still holds."""
    cutoff = to_utc(now) - ENTRY_LOOKBACK
    return max(cutoff, to_utc(horizon)) if horizon is not None else cutoff


def keys_with_entries(
    keys: Sequence[OperationKey], entry_operations: Iterable[tuple[str, str]],
) -> set[OperationKey]:
    """The keys that count only their entry spans, from the (service, operation) pairs that have a
    deciding span: ``operation_name=None`` when any operation of its service does."""
    pairs = set(entry_operations)
    services = {service for service, _ in pairs}
    return {
        key for key in keys
        if (key.service_name in services if key.operation_name is None else (key.service_name, key.operation_name) in pairs)
    }


@dataclass(frozen=True)
class EntryRule:
    """What a store decided for a read's keys: those with a deciding span since ``entry_cutoff``, which
    count only their entry spans (``SliSet.SERVED``), and how many days back it looked for one. Every
    bucket of the read says so (``SliBucket.sli_set``, ``entry_lookback_days``), so a reader knows which
    set it counted without asking again. ``ALL_SPANS`` is a read with all_spans: no SLI, nothing decided."""

    keys: frozenset[OperationKey]
    lookback_days: int | None

    @classmethod
    def decided(
        cls, keys: Sequence[OperationKey], entry_operations: Iterable[tuple[str, str]], now: datetime, cutoff: datetime,
    ) -> EntryRule:
        """The rule for ``keys``, from the pairs with a deciding span since ``cutoff`` (``entry_cutoff(now, …)``)."""
        return cls(frozenset(keys_with_entries(keys, entry_operations)), round((to_utc(now) - to_utc(cutoff)) / DAY))

    def sli_set(self, key: OperationKey) -> SliSet:
        return SliSet.SERVED if key in self.keys else SliSet.ALL


ALL_SPANS = EntryRule(frozenset(), None)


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


def check_resolution(resolution: timedelta) -> None:
    """Reject a resolution no store reads at: whole minutes or whole hours (``RESOLUTIONS``)."""
    if resolution not in RESOLUTIONS:
        raise TelemetryRequestError("a series is read in whole minutes or whole hours")


def plan_series(
    start: datetime, end: datetime, step: timedelta, *, now: datetime | None = None,
    minute_horizon: timedelta = MINUTE_HORIZON, resolution: timedelta | None = None,
) -> SeriesPlan:
    """Apply the resolution rule. Raises ValueError for an empty or oversized series.

    ``now``: the caller's, which its range was built from (``present``).
    ``minute_horizon``: how far back minute data reaches (a store keeping minute rollups
    for less than 7 days passes its retention, so older ranges read the hourly ones).
    ``resolution``: MINUTE or HOUR, used instead of the rule: a bucket of a chart read again
    at the resolution the chart's plan chose (see the module's notes).
    """
    start, end = to_utc(start), to_utc(end)
    if end <= start:
        raise TelemetryRequestError("end must be after start")
    if step <= timedelta(0):
        raise TelemetryRequestError("step must be positive")
    now = present(now)
    if resolution is None:
        resolution = resolution_for(start, now, minute_horizon)
    else:
        check_resolution(resolution)
    step = resolution * math.ceil(step / resolution)
    aligned = floor_to(start, step)
    if math.ceil((end - aligned) / step) > MAX_BUCKETS_PER_KEY:
        raise TelemetryRequestError(
            f"series would have more than {MAX_BUCKETS_PER_KEY} buckets; use a larger step",
        )
    return SeriesPlan(start=aligned, end=end, step=step, resolution=resolution)


@dataclass
class SliCell:
    """What a store collected for one (service, operation, bucket): entry spans (deciding ones and
    INTERNAL roots), and those whose kind it can't tell, apart from the others. Which of the two a key
    counts depends on the key."""

    total: float = 0.0
    errors: float = 0.0
    latency: dict[int, float] = field(default_factory=dict)  # histogram bucket -> weight
    other_total: float = 0.0
    other_errors: float = 0.0
    other_latency: dict[int, float] = field(default_factory=dict)

    def add(self, weight: float, errors: float, latency_bucket: int | None, *, entry: bool) -> None:
        """Add some spans to this cell: their weight, how much of it failed, and their histogram bucket."""
        if entry:
            self.total += weight
            self.errors += errors
        else:
            self.other_total += weight
            self.other_errors += errors
        if latency_bucket is not None:
            latency = self.latency if entry else self.other_latency
            latency[latency_bucket] = latency.get(latency_bucket, 0.0) + weight


def _counted(parts: Sequence[SliCell], only_entries: bool) -> tuple[float, float, dict[int, float], float]:
    """The total, errors and histogram of some cells, as a key counts them, and the weight it left out."""
    total = sum(p.total + (0.0 if only_entries else p.other_total) for p in parts)
    errors = sum(p.errors + (0.0 if only_entries else p.other_errors) for p in parts)
    latency = histogram.merge(
        m for p in parts for m in ((p.latency,) if only_entries else (p.latency, p.other_latency))
    )
    return total, errors, latency, sum(p.other_total for p in parts) if only_entries else 0.0


CellKey = tuple[str, str, datetime]  # (service, operation, bucket start)


def assemble_series(
    plan: SeriesPlan,
    keys: Sequence[OperationKey],
    cells: Mapping[CellKey, SliCell],
    *,
    with_p50: bool = False,
    with_latency: bool = False,
    with_p99: bool = True,
    rule: EntryRule = ALL_SPANS,
) -> dict[OperationKey, SliSeries]:
    """Dense series for every key from per-operation cells.

    A key with ``operation_name=None`` sums every operation of its service. A key in
    ``rule.keys`` counts only its cells' entry parts.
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
            total, errors, latency, uncounted = _counted(per_bucket.get(bucket_start, []), key in rule.keys)
            buckets.append(SliBucket(
                start=bucket_start,
                total=total,
                errors=errors,
                uncounted=uncounted,
                sli_set=rule.sli_set(key),
                entry_lookback_days=rule.lookback_days,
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


def _times_of(
    key: OperationKey, entries: Mapping[tuple[str, str], datetime], others: Mapping[tuple[str, str], datetime],
    entry_keys: Collection[OperationKey],
) -> Iterator[datetime]:
    """The times a key counts, from each (service, operation)'s entry spans and, if it counts them, others."""
    for times in (entries,) if key in entry_keys else (entries, others):
        for (service, operation), when in times.items():
            if service == key.service_name and (key.operation_name is None or operation == key.operation_name):
                yield when


def last_by_key(
    keys: Sequence[OperationKey], lasts: Mapping[tuple[str, str], datetime],
    others: Mapping[tuple[str, str], datetime] | None = None, entry_keys: Collection[OperationKey] = (),
) -> dict[OperationKey, datetime | None]:
    """``sli_last_bucket``'s answer from each (service, operation)'s last bucket:
    ``operation_name=None`` takes its service's latest, a key with no requests None."""
    return {key: max(_times_of(key, lasts, others or {}, entry_keys), default=None) for key in keys}


def first_by_key(
    keys: Sequence[OperationKey], firsts: Mapping[tuple[str, str], datetime],
    others: Mapping[tuple[str, str], datetime] | None = None, entry_keys: Collection[OperationKey] = (),
) -> dict[OperationKey, datetime | None]:
    """``sli_first_request``'s answer from each (service, operation)'s first bucket:
    ``operation_name=None`` takes its service's earliest, a key with no requests None."""
    return {key: min(_times_of(key, firsts, others or {}, entry_keys), default=None) for key in keys}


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

    ``now``: the caller's, which its range was built from (``present``): a window of
    [now − 7 days, now) reads minutes.
    ``horizon``: the oldest time retention still keeps (data older is gone or going), as
    of the same now. A whole minute (or hour) after it is held; one it cuts through isn't.
    A retention pass after the caller read its now cuts a moment later than that, so on a store
    whose horizon is now less its retention, the first whole minute can be short what it took.
    ``store_start``: when the store began holding telemetry; nothing exists before it, so
    the bucket it falls in is complete.
    """
    start, end = to_utc(start), to_utc(end)
    if end <= start:
        raise TelemetryRequestError("end must be after start")
    now = present(now)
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
    rule: EntryRule = ALL_SPANS,
) -> dict[OperationKey, SliBucket]:
    """One bucket per key from per-operation cells; ``operation_name=None`` sums the service, and a
    key in ``rule.keys`` counts only its cells' entry parts."""
    result: dict[OperationKey, SliBucket] = {}
    for key in keys:
        parts = [
            cell for (service, operation), cell in cells.items()
            if service == key.service_name and (key.operation_name is None or operation == key.operation_name)
        ]
        total, errors, latency, uncounted = _counted(parts, key in rule.keys)
        result[key] = SliBucket(
            start=plan.start,
            total=total,
            errors=errors,
            uncounted=uncounted,
            sli_set=rule.sli_set(key),
            entry_lookback_days=rule.lookback_days,
            latency_p99_ms=histogram.quantile(latency, 0.99) if with_p99 and total > 0 else None,
            latency_p50_ms=histogram.quantile(latency, 0.5) if with_p50 and total > 0 else None,
            latency=latency if with_latency else None,
        )
    return result
