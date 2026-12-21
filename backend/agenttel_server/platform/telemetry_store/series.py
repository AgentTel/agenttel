"""The SLI series time rule every store shares.

    requested (start, end, step), and the caller's now
            │
            ▼
    resolution = 1 minute if start is within 7 days of now (or the store's minute
                 retention, if shorter), else 1 hour; or the one the caller pins
    step       = requested step rounded up to a multiple of the resolution
    start      = floored to a multiple of the step since the Unix epoch (UTC)
    counted    = that start, or, where the caller asks (``from_range_start``), the
                 requested start floored to the resolution, as a window's is
            │
            ▼
    buckets [start, start + step), …, up to the last one that begins before end

A span belongs to the series when its time, floored to the resolution, is in
[counted, end); it lands in the bucket whose range holds that floored time.
Flooring to the resolution first is what lets a store answer from minute or
hourly rollups and still agree exactly with a store that reads raw spans.

Counted from the range's start, a series adds up to ``sli_window`` over the same range: its
first bucket keeps its start on the step's grid and holds only its part from there on, as its
last holds only its part before the end. An SLO's charts ask for it, so they count what the
budget counts. Counted from the first bucket's start, every bucket but the last is a whole one.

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

The lookback has a start and no end: a deciding span written after a read's now decides that read
too. ClickHouse keeps only each operation's latest deciding span (sli_entry_ops), so whether one
came before a given now can't be asked of it, and every store answers as it does. A read pinned to
an earlier now (a chart's drill-down, at the chart's as_of) then counts SERVED for a key whose
first deciding span came since, where the chart counted ALL; the drill-down's one refetch of the
chart settles it.

A breakdown (``sli_breakdown``) counts every operation of a key as the key counts it: in a served
service, an operation that only calls out counts nothing, its spans uncounted, so the operations add
up to the key's series.
"""

from __future__ import annotations

import math
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from agenttel_server.models.telemetry_store import (
    OperationKey,
    OperationSeries,
    SliBreakdown,
    SliBucket,
    SliRank,
    SliSeries,
    SliSet,
)
from agenttel_server.platform.telemetry_store import histogram
from agenttel_server.platform.telemetry_store.base import (
    MAX_BREAKDOWN_BUCKETS,
    MAX_BREAKDOWN_OPERATIONS,
    MAX_BUCKETS_PER_KEY,
    TelemetryRequestError,
)

MINUTE = timedelta(minutes=1)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
# What a series can be read at: every store keeps (or computes) minute and hourly buckets, no others.
RESOLUTIONS = (MINUTE, HOUR)
# How far back every store reads minutes; hours past it. A rule of resolution, sized with
# MAX_BUCKETS_PER_KEY (7 days of minutes), not of what's kept: raw spans kept for longer don't move
# it, and a store that keeps its minutes for less passes that instead (plan_series).
MINUTE_HORIZON = timedelta(days=7)
# How far back a key's deciding spans are looked for: the longest window an SLO can be created with.
ENTRY_LOOKBACK = timedelta(days=90)
# A breakdown compares ranks in thousandths of a request (rank_key).
RANK_STEPS = 1000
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
    counted_from: datetime | None = None  # inside the first bucket, on the resolution's grid; None: from start

    @property
    def counts_from(self) -> datetime:
        """Where the first bucket starts counting: its own start, or later where the caller asked."""
        return self.start if self.counted_from is None else self.counted_from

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
        if floored < self.counts_from or floored >= self.end:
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
    from_range_start: bool = False,
) -> SeriesPlan:
    """Apply the resolution rule. Raises ValueError for an empty or oversized series.

    ``now``: the caller's, which its range was built from (``present``).
    ``minute_horizon``: how far back minute data reaches (a store keeping minute rollups
    for less than 7 days passes its retention, so older ranges read the hourly ones).
    ``resolution``: MINUTE or HOUR, used instead of the rule: a bucket of a chart read again
    at the resolution the chart's plan chose (see the module's notes).
    ``from_range_start``: count from ``start`` floored to the resolution, as ``plan_window`` does, not from
    the first bucket's start.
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
    return SeriesPlan(
        start=aligned, end=end, step=step, resolution=resolution,
        counted_from=floor_to(start, resolution) if from_range_start else None,
    )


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


Counted = tuple[float, float, dict[int, float], float]  # total, errors, histogram, weight left uncounted


def _counted(parts: Sequence[SliCell], only_entries: bool) -> Counted:
    """The total, errors and histogram of some cells, as a key counts them, and the weight it left out."""
    total = sum(p.total + (0.0 if only_entries else p.other_total) for p in parts)
    errors = sum(p.errors + (0.0 if only_entries else p.other_errors) for p in parts)
    latency = histogram.merge(
        m for p in parts for m in ((p.latency,) if only_entries else (p.latency, p.other_latency))
    )
    return total, errors, latency, sum(p.other_total for p in parts) if only_entries else 0.0


def _as_bucket(
    start: datetime, counted: Counted, key: OperationKey, rule: EntryRule, *,
    with_p50: bool, with_latency: bool, with_p99: bool,
) -> SliBucket:
    """A key's bucket from what it counted there: percentiles and the histogram only as asked for."""
    total, errors, latency, uncounted = counted
    return SliBucket(
        start=start,
        total=total,
        errors=errors,
        uncounted=uncounted,
        sli_set=rule.sli_set(key),
        entry_lookback_days=rule.lookback_days,
        latency_p99_ms=histogram.quantile(latency, 0.99) if with_p99 and total > 0 else None,
        latency_p50_ms=histogram.quantile(latency, 0.5) if with_p50 and total > 0 else None,
        latency=latency if with_latency else None,
    )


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
        buckets = [
            _as_bucket(
                bucket_start, _counted(per_bucket.get(bucket_start, []), key in rule.keys), key, rule,
                with_p50=with_p50, with_latency=with_latency, with_p99=with_p99,
            )
            for bucket_start in plan.bucket_starts()
        ]
        result[key] = SliSeries(key=key, step=plan.step, resolution=plan.resolution, buckets=buckets)
    return result


def plan_breakdown(
    start: datetime, end: datetime, step: timedelta, *, now: datetime, resolution: timedelta, max_operations: int,
    from_range_start: bool = False,
) -> SeriesPlan:
    """``sli_breakdown``'s plan: ``plan_series`` pinned to ``resolution``, as a chart's bucket is read again.
    Raises TelemetryRequestError over MAX_BREAKDOWN_BUCKETS buckets, or for naming fewer than one operation
    or more than MAX_BREAKDOWN_OPERATIONS: a store returns a row a bucket for each it names, and one for the
    others."""
    if not 1 <= max_operations <= MAX_BREAKDOWN_OPERATIONS:
        raise TelemetryRequestError(f"a breakdown names between 1 and {MAX_BREAKDOWN_OPERATIONS} operations")
    plan = plan_series(start, end, step, now=now, resolution=resolution, from_range_start=from_range_start)
    if math.ceil((plan.end - plan.start) / plan.step) > MAX_BREAKDOWN_BUCKETS:
        raise TelemetryRequestError(
            f"a breakdown has at most {MAX_BREAKDOWN_BUCKETS} buckets; use a larger step",
        )
    return plan


def rank_value(rank: SliRank, total: float, errors: float, latency: Mapping[int, float]) -> float:
    """Where an operation stands in a breakdown, from what the key counts of it over the whole read: its
    errors, its requests, or its weight in histogram buckets above the rank's (queries.SLI_BREAKDOWN in SQL)."""
    if rank.by == "errors":
        return errors
    if rank.by == "total":
        return total
    return histogram.weight_above_bucket(latency, rank.over_bucket)


def rank_key(value: float) -> float:
    """A rank as a breakdown compares it: to the nearest thousandth of a request (RANK_STEPS). A sum of
    fractional weights differs in its last bits by the order it was added in, and ClickHouse adds in parallel,
    so two ranks equal within that would otherwise split the 50th place differently by store. Equal here, they
    go by name. floor(x × RANK_STEPS + 0.5), the same IEEE arithmetic queries.SLI_BREAKDOWN does in SQL."""
    return math.floor(value * RANK_STEPS + 0.5)


def _summed(start: datetime, parts: Sequence[SliBucket], key: OperationKey, rule: EntryRule) -> SliBucket:
    """Some rows' buckets at one start added up, in order, as a breakdown's series has them."""
    return _as_bucket(
        start,
        (
            sum((b.total for b in parts), 0.0),
            sum((b.errors for b in parts), 0.0),
            histogram.merge(b.latency or {} for b in parts),
            sum((b.uncounted for b in parts), 0.0),
        ),
        key, rule, with_p50=True, with_latency=True, with_p99=True,
    )


def assemble_breakdown(
    plan: SeriesPlan,
    key: OperationKey,
    cells: Mapping[CellKey, SliCell],
    *,
    rule: EntryRule,
    rank: SliRank,
    max_operations: int,
    folded: tuple[Mapping[datetime, SliCell], int] | None = None,
) -> SliBreakdown:
    """``sli_breakdown``'s answer from per-operation cells, every operation counted as the key counts it.

        the key's operations ───────▶ ranked by ``rank`` over the whole read (``rank_value``), compared to a
                                      thousandth of a request (``rank_key``), ties by name
        the first max_operations ───▶ operations: a dense series each, histograms and no percentiles
        the rest ───────────────────▶ others: their cells summed, a dense series, the same
        series ─────────────────────▶ operations, then others, added up bucket by bucket, with percentiles

    ``folded``: a store that ranked and folded in its query (ClickHouse) passes only the named operations'
    cells, and the others' cells by bucket, with how many operations they sum.
    """
    only_entries = key in rule.keys
    starts = plan.bucket_starts()
    by_operation: dict[str, dict[datetime, SliCell]] = {}
    for (service, operation, bucket), cell in cells.items():
        if service == key.service_name and (key.operation_name is None or operation == key.operation_name):
            by_operation.setdefault(operation, {})[bucket] = cell

    def place(operation: str) -> tuple[float, str]:
        total, errors, latency, _ = _counted(list(by_operation[operation].values()), only_entries)
        return -rank_key(rank_value(rank, total, errors, latency)), operation

    def dense(parts: Mapping[datetime, Sequence[SliCell]]) -> list[SliBucket]:
        # Histograms and no percentiles: a caller adds a row's buckets up and reads one from what they merge
        # to, and up to 51 rows of MAX_BREAKDOWN_BUCKETS would be two sorts of every histogram for nothing.
        return [
            _as_bucket(
                start, _counted(parts.get(start, ()), only_entries), key, rule,
                with_p50=False, with_latency=True, with_p99=False,
            )
            for start in starts
        ]

    ranked = sorted(by_operation, key=place)
    named, rest = ranked[:max_operations], ranked[max_operations:]
    left_over: dict[datetime, list[SliCell]] = {}
    for operation in rest:
        for bucket, cell in by_operation[operation].items():
            left_over.setdefault(bucket, []).append(cell)
    other_operations = len(rest)
    if folded is not None:
        for bucket, cell in folded[0].items():
            left_over.setdefault(bucket, []).append(cell)
        other_operations += folded[1]

    operations = [
        OperationSeries(operation=operation, buckets=dense({b: [c] for b, c in by_operation[operation].items()}))
        for operation in named
    ]
    others = OperationSeries(operation="", buckets=dense(left_over)) if other_operations or left_over else None
    rows = [*operations, *([others] if others else [])]
    return SliBreakdown(
        series=SliSeries(
            key=key, step=plan.step, resolution=plan.resolution,
            buckets=[_summed(start, [row.buckets[i] for row in rows], key, rule) for i, start in enumerate(starts)],
        ),
        operations=operations,
        others=others,
        other_operations=other_operations,
    )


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


def first_counted(
    resolution: timedelta, *, horizon: datetime | None = None, store_start: datetime | None = None,
) -> datetime | None:
    """Where SLI reads at a resolution start counting, None when nothing cuts them: the later of

    - ``horizon``, the oldest time retention still keeps, rounded up: a bucket it cuts through isn't whole.
    - ``store_start``, when the store began holding telemetry, rounded down: the bucket it falls in is whole,
      since the store holds all there is of it. A span that ended before that (written later, with its own
      older time) is counted by no read but ``sli_inside``, which cuts by retention alone: what a correction
      covers is taken out only from where the read it's taken from counts.
    """
    cuts = []
    if horizon is not None:
        cuts.append(ceil_to(horizon, resolution))
    if store_start is not None:
        cuts.append(floor_to(store_start, resolution))
    return max(cuts, default=None)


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
    ``store_start``: when the store began holding telemetry; the bucket it falls in is
    complete, and none before it counts (``first_counted``, where a series is cut too).
    """
    start, end = to_utc(start), to_utc(end)
    if end <= start:
        raise TelemetryRequestError("end must be after start")
    now = present(now)
    resolution = resolution_for(start, now, minute_horizon)
    covered = floor_to(start, resolution)
    cut = first_counted(resolution, horizon=horizon, store_start=store_start)
    if cut is not None:
        covered = max(covered, cut)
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
        result[key] = _as_bucket(
            plan.start, _counted(parts, key in rule.keys), key, rule,
            with_p50=with_p50, with_latency=with_latency, with_p99=with_p99,
        )
    return result
