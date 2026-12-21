"""A selection of an SLO chart's bars, broken down (GET /api/slos/{id}/breakdown), and the stored
requests behind them (GET /api/slos/{id}/bad-requests).

    pin (platform/drill.parse_pin)
      │
      ▼  read 1: sli_breakdown of the SLO's key with the chart's plan (now=as_of, its resolution),
      │  at By time's cell: the cells the chart's bars are made of, split by operation
      ├─▶ the open cell  in a bucket still filling, the cell holding as_of (drill.open_cell): its rollups,
      │                  read since, hold what ended after as_of too, so one turn at the gate counts it from
      │                  the stored spans over [its start, as_of), by the list's rule: requests, failed, bad.
      │                  A count that can't finish is its rollups less the stored spans past as_of in it
      │                  (drill.open_tail); a cell after it, all past as_of, counts none
      ├─▶ figures        every cell added up, as the chart draws a bucket (charts.series_bucket), the open
      │                  cell as counted: so far, to as_of
      ├─▶ By time        the cells as bars (drill.regroup), the last holding the open cell as counted; inside
      │                  an hourly chart's settled selection of under 60 hours, read 2 in minutes, kept only
      │                  when it adds up to the figures
      ├─▶ By operation   a whole service's SLO: the store's ranked rows and the others, by the SLO's rule
      ├─▶ By duration    a latency SLO: definition.slow_bands of the merged histogram
      └─▶ traces, activity_from: what the request list and the audit log still hold, on the request's clock

Every section of a settled selection comes from read 1's cells, so each adds up to ``figures.bad`` by
construction, within float order (``drill.same_count``). In a bucket still filling, By time adds up to the
figures too, but By operation and By duration are the rollups' as read, past as_of (the panel scales them to
the figures), as only stored spans can say what a cell held at an earlier instant. Every rollup read here
is a lookup (sli_breakdown, and sli_series with ``lookup=True``): whoever waits on the panel can move on,
and the store stops it at its lookup limit. What's bad, how operations rank and what the bad requests are
grouped by come from ``definition``: nothing here asks what kind of SLO it has. By status isn't here:
status codes are only on stored spans, so it comes with the request list.

    pin, order, limit, operation, group
      │
      ▼  the key's cells with the chart's plan, at read 1's cell: sli_series, or a named row of read 1 for
      │  operation= on a whole service's SLO; matched is their bad, what the bars (or that row) count
      ├─▶ the stored spans, by the bars' own rule (definition.bad_spans, the read's sli_set), over
      │   drill.raw_window: held since the bars began counting and on the request's clock
      ├─▶ guide: where the cells say the newest or slowest are (a whole service's newest, to the minute),
      │   from rollup reads only
      ├─▶ one turn at the gate (drill.raw_slot): in a bucket still filling, the open cell's bad counted to
      │   as_of as the breakdown counts it, in matched in place of its rollups' (a cell after it counting
      │   none); then count_spans, by status with group=status, and find_spans where the guide says, once
      │   more over the whole window if short
      └─▶ limited_by: why the stored spans can't cover matched; By status's rest goes under the first
          reason, so it never holds what ended after as_of, which no reason explains

The service page's breakdown and request list (platform/service_drill.py) read through the same
helpers, each told by its caller what it counts: by_time_cells, traces_held, guide, count_stored and
list_stored.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta

from agenttel_server.models.drill import (
    DrillByTime,
    DrillOperations,
    DrillRule,
    DrillTraces,
    DurationBand,
    OperationRow,
    OtherOperations,
    RequestPage,
    SloBreakdown,
    SloDrillBar,
    SloFigures,
    StoredSpans,
    TracesLink,
)
from agenttel_server.models.slo import SloDefinition, SloSeriesBucket
from agenttel_server.models.telemetry_store import (
    OperationKey,
    SliBreakdown,
    SliBucket,
    SliRank,
    SliSet,
    SpanCount,
    SpanGroupBy,
    SpanOrder,
    SpanQuery,
    SpanRecord,
)
from agenttel_server.platform.drill import (
    REQUEST_PAGE,
    Bar,
    BarPlan,
    DrillRequestError,
    Pin,
    after_as_of,
    bars_for,
    check_page,
    held_traces,
    limited_by,
    merge_buckets,
    minute_bars,
    newest_cell,
    newest_range,
    open_cell,
    open_tail,
    raw_end,
    raw_slot,
    raw_window,
    regroup,
    request_row,
    same_count,
    slowest_bucket,
    split_cell,
    status_groups,
)
from agenttel_server.platform.retention import retention_policy
from agenttel_server.platform.slo.charts import series_bucket
from agenttel_server.platform.slo.definition import (
    BadSpans,
    bad_spans,
    drill_defaults,
    needs_latency,
    sli_counts,
    slow_bands,
)
from agenttel_server.platform.slo.reads import slo_key
from agenttel_server.platform.slo.windows import Counts
from agenttel_server.platform.telemetry_store import TelemetryQueryLimitError, telemetry_store
from agenttel_server.platform.telemetry_store.base import DRILL_SPANS_SECONDS
from agenttel_server.platform.telemetry_store.series import MINUTE, floor_to, to_utc

logger = logging.getLogger(__name__)


async def _read_one(tenant_id: str, key: OperationKey, pin: Pin, bars: BarPlan, rank: SliRank) -> SliBreakdown:
    """Read 1: the key's cells with the chart's plan, at By time's cell, split by operation. The breakdown
    and a request list for one of its named operations read the same, so they name the same rows."""
    return await telemetry_store.sli_breakdown(
        tenant_id, key, pin.start, pin.end, bars.cell, resolution=pin.resolution, rank=rank, from_range_start=True,
        now=pin.as_of,
    )


async def traces_held(pin: Pin, now: datetime) -> DrillTraces:
    """The stored spans a request list reads, on the request's clock, from where the bars began counting."""
    return held_traces(
        pin,
        await telemetry_store.span_retention_horizon(now=now),
        counted_from=await telemetry_store.sli_held_from(pin.resolution, now=pin.as_of),
    )


async def slo_breakdown(tenant_id: str, slo: SloDefinition, pin: Pin, *, now: datetime) -> SloBreakdown:
    """The selected bars' figures and how they split, from one read of the chart's rollups planned as the
    chart's was, and a second, in minutes, only for By time inside an hourly chart. In a bucket still
    filling, the cell holding as_of is counted to as_of from the stored spans (``_open_counts``), in the
    figures and By time alike.

    ``now`` is the request's own clock (the held clock): which raw spans a request list can still read,
    and how far back the audit log reaches. What the figures count is the pin's (its as_of).

    Raises ``TelemetryStoreUnavailableError`` when the store can't answer, ``TelemetryQueryLimitError``
    when it refuses the read as too costly, and, in a bucket still filling, DrillBusyError when the
    tenant's raw reads are all taken.
    """
    key = slo_key(slo)
    defaults = drill_defaults(slo)
    bars = bars_for(pin, pin.resolution)
    read = await _read_one(tenant_id, key, pin, bars, defaults.rank)
    whole = merge_buckets(read.series.buckets, pin.start)
    opened = await _open_counts(tenant_id, slo, key, pin, read.series.buckets, bars.cell, whole.sli_set, now=now)
    figures = _so_far(slo, read.series.buckets, pin.start, opened)
    any_bad = figures.bad > 0
    cells, bars = await by_time_cells(
        tenant_id, key, pin, read.series.buckets, bars, whole,
        bad=lambda bucket: sli_counts(slo, bucket).bad, what=f"SLO {slo.id}",
    )
    bad = bad_spans(slo)
    kept_from = await retention_policy.audit_kept_from(tenant_id, now)
    return SloBreakdown(
        slo_id=slo.id,
        from_=pin.start,
        to=pin.end,
        as_of=pin.as_of,
        in_progress=pin.in_progress,
        settling=pin.settling,
        figures=SloFigures(**figures.model_dump(exclude={"start"})),
        rule=DrillRule(
            slow_over_ms=bad.slow_over_ms if bad is not None else None,
            sli_set=whole.sli_set,
            entry_lookback_days=whole.entry_lookback_days,
        ),
        by_time=DrillByTime(
            bar_seconds=int(bars.width.total_seconds()),
            anchored=bars.anchored,
            bars=[_bar(slo, bar, cells, bars.cell, opened) for bar in regroup(cells, pin, bars)],
        ),
        group_by=defaults.group,
        operations=_operations(slo, read, pin, any_bad=any_bad) if defaults.group == "operation" else None,
        durations=_durations(slo, whole, any_bad=any_bad) if defaults.group == "duration" else None,
        traces=await traces_held(pin, now),
        activity_from=kept_from if kept_from is not None and kept_from > pin.start else None,
        slo_updated_at=slo.updated_at,
    )


async def by_time_cells(
    tenant_id: str, key: OperationKey, pin: Pin, cells: Sequence[SliBucket], bars: BarPlan, whole: SliBucket, *,
    bad: Callable[[SliBucket], float], all_spans: bool = False, what: str,
) -> tuple[Sequence[SliBucket], BarPlan]:
    """By time's cells and the bars they make: read 1's, or, inside an hourly chart's selection, minutes
    from a second read where the store holds them for the whole selection and it ends on the hour
    (``drill.minute_bars``). Those count what the chart's hours did, and are kept only if their requests,
    errors and ``bad`` add up to the figures (``whole``); else By time stays in hours, and the difference
    is logged under ``what``. ``all_spans``: the key counts every span, as a chart that isn't an SLI's."""
    if pin.resolution == MINUTE:
        return cells, bars
    finer = minute_bars(pin, await telemetry_store.sli_held_from(MINUTE, now=pin.as_of))
    if finer is None:
        return cells, bars
    found = (await telemetry_store.sli_series(
        tenant_id, [key], pin.start, pin.end, finer.cell, with_latency=True, all_spans=all_spans, resolution=MINUTE,
        from_range_start=True, lookup=True, now=pin.as_of,
    )).get(key)
    minutes = found.buckets if found is not None else []
    in_minutes = merge_buckets(minutes, pin.start)
    pairs = ((in_minutes.total, whole.total), (in_minutes.errors, whole.errors), (bad(in_minutes), bad(whole)))
    if all(same_count(a, b) for a, b in pairs):
        return minutes, finer
    logger.warning(
        "%s: minutes over [%s, %s) counted (requests, errors, bad) %s, its hours %s: By time stays in hours",
        what, pin.start.isoformat(), pin.end.isoformat(), [a for a, _ in pairs], [b for _, b in pairs],
    )
    return cells, bars


# -- a bucket still filling ----------------------------------------------------------------


@dataclass(frozen=True)
class OpenCell:
    """A bucket still filling's cell holding as_of, as its bar counted it: the stored spans that ended in it
    by as_of (``drill.open_cell``), by the bars' rule (the read's sli_set, weights summed). Its rollups, read
    since, also hold what ended after. Where a count can't be made that way (out of time, or at the cap), it's
    the rollups' as read less what ended after as_of in the cell (``_to_as_of``); where every request or the
    failed ones can't be counted even so, that number is the rollups' as read.

    ``start`` is the cell's own, as the read's cells have it; ``counted_from`` is where it counts from, the
    selection's start or the store's when that's inside the cell."""

    start: datetime
    counted_from: datetime
    total: float
    errors: float
    bad: float


async def _open_cell(pin: Pin, width: timedelta) -> tuple[datetime, datetime] | None:
    """``drill.open_cell`` from where the store's counting starts, as the bars' read of it had it."""
    return open_cell(pin, width, await telemetry_store.sli_held_from(pin.resolution, now=pin.as_of))


async def _counted_weight(tenant_id: str, query: SpanQuery, *, now: datetime) -> float | None:
    """What ``query``'s stored spans weigh, as a figure counts them: None when the count can't finish, out of
    its time or at its cap, where part of it would read as the whole."""
    count = await count_stored(tenant_id, query, now=now)
    return None if count is None or count.capped else count.weight


async def _to_as_of(
    tenant_id: str, query: SpanQuery, cell: tuple[datetime, datetime], tail: tuple[datetime, datetime] | None,
    rolled: float, *, now: datetime,
) -> float | None:
    """What ``query``'s population (by one of a figure's rules) weighs in the cell holding as_of up to it
    (``drill.open_cell``): 0 for an empty one, else counted from the stored spans. Where that count can't
    finish, out of its time or at its cap (an hour's cell of a busy service), the cell's rollups as read
    (``rolled``) less what the stored spans weigh past as_of in it (``drill.open_tail``), only what ended
    since the chart was drawn; None when that can't finish either. The caller holds a turn at the gate."""
    start, end = cell
    if start >= end:
        return 0.0
    counted = await _counted_weight(tenant_id, query.model_copy(update={"start": start, "end": end}), now=now)
    if counted is not None or tail is None:
        return counted
    late = await _counted_weight(tenant_id, query.model_copy(update={"start": tail[0], "end": tail[1]}), now=now)
    return max(0.0, rolled - late) if late is not None else None


async def _open_counts(
    tenant_id: str, slo: SloDefinition, key: OperationKey, pin: Pin, cells: Sequence[SliBucket], width: timedelta,
    sli_set: SliSet, *, now: datetime,
) -> OpenCell | None:
    """In a bucket still filling, read 1's cell (``width`` wide) holding as_of, counted to as_of in one turn at
    the gate (``_to_as_of``): its bad requests by ``definition.bad_spans``, as the request list counts them,
    its failed ones and every one. None for a closed bucket; for an SLO that can't be measured, which counts
    nothing bad; and when the bad ones can't be counted, which leaves the cell the rollups', as read, as the
    list's matched is then. A cell its rollups hold nothing in has nothing stored by as_of either: no read.
    """
    found, bad = await _open_cell(pin, width), bad_spans(slo)
    if found is None or bad is None:
        return None
    start, end = found
    cell_start = floor_to(start, width)
    rolled = merge_buckets([cell for cell in cells if to_utc(cell.start) == cell_start], start)
    if start >= end or not rolled.total > 0:
        return OpenCell(start=cell_start, counted_from=start, total=0.0, errors=0.0, bad=0.0)
    tail = open_tail(pin, width)
    every = SpanQuery(
        service_name=key.service_name, operation_name=key.operation_name, entry_only=sli_set == SliSet.SERVED,
        start=start, end=end, weighted_only=True,
    )
    async with raw_slot(tenant_id):
        counted = await _to_as_of(
            tenant_id, every.model_copy(update={"errors_only": bad.errors_only, "over_bucket": bad.over_bucket}), found,
            tail, sli_counts(slo, rolled).bad, now=now,
        )
        if counted is None:
            return None
        failed = counted if bad.errors_only else await _to_as_of(
            tenant_id, every.model_copy(update={"errors_only": True}), found, tail, rolled.errors, now=now,
        )
        total = await _to_as_of(tenant_id, every, found, tail, rolled.total, now=now)
    return OpenCell(
        start=cell_start,
        counted_from=start,
        total=total if total is not None else rolled.total,
        errors=failed if failed is not None else rolled.errors,
        bad=counted,
    )


def _so_far(slo: SloDefinition, cells: Sequence[SliBucket], start: datetime, opened: OpenCell | None) -> SloSeriesBucket:
    """``cells`` added up at ``start`` as the chart adds a bucket's (``charts.series_bucket``), and in a bucket
    still filling, as of as_of: the cells before its cell holding as_of (``opened``) from the rollups, that one
    as counted to as_of, not as its rollups count it, when ``start`` is at or before it, and none after it,
    every span of which ended after as_of. The p99 stays the rollups' merged histogram's: a percentile to
    read, not a count."""
    if opened is None:
        return series_bucket(slo, merge_buckets(cells, start))
    held = [cell for cell in cells if to_utc(cell.start) <= opened.start]
    closed = merge_buckets([cell for cell in held if to_utc(cell.start) < opened.start], start)
    counts = sli_counts(slo, closed)
    here = opened if start <= opened.counted_from else replace(opened, total=0.0, errors=0.0, bad=0.0)
    counted = merge_buckets(held, start).model_copy(update={
        "total": closed.total + here.total, "errors": closed.errors + here.errors, "latency": None,
    })
    return series_bucket(slo, counted, Counts(counts.total + here.total, counts.bad + here.bad))


def _bar(
    slo: SloDefinition, bar: Bar, cells: Sequence[SliBucket], width: timedelta, opened: OpenCell | None,
) -> SloDrillBar:
    """One of By time's bars, from cells ``width`` wide, counted as the chart counts a bucket; from a bucket still filling's cell holding
    as_of on, as of as_of (``_so_far``), so the bars add up to the figures."""
    if opened is None or bar.end <= opened.start:
        return SloDrillBar(**series_bucket(slo, bar.bucket).model_dump(), end=bar.end)
    # By where a cell ends: the first bar can start inside its first cell, at the selection's start.
    inside = [cell for cell in cells if to_utc(cell.start) < bar.end and to_utc(cell.start) + width > bar.start]
    return SloDrillBar(**_so_far(slo, inside, bar.start, opened).model_dump(), end=bar.end)


def _operations(slo: SloDefinition, read: SliBreakdown, pin: Pin, *, any_bad: bool) -> DrillOperations:
    """By operation, in the store's order (by bad, ties by name): each named operation's cells added up as
    the chart adds a bucket's, and the others' together. None of them with nothing bad to group."""
    if not any_bad:
        return DrillOperations(rows=[], others=None)

    def added_up(buckets: Sequence[SliBucket]) -> SloSeriesBucket:
        return series_bucket(slo, merge_buckets(buckets, pin.start))

    rows = []
    for operation in read.operations:
        counted = added_up(operation.buckets)
        rows.append(OperationRow(operation=operation.operation, total=counted.total, bad=counted.bad, sli=counted.sli))
    others = None
    if read.others is not None:
        rest = added_up(read.others.buckets)
        others = OtherOperations(operations=read.other_operations, total=rest.total, bad=rest.bad)
    return DrillOperations(rows=rows, others=others)


def _durations(slo: SloDefinition, whole: SliBucket, *, any_bad: bool) -> list[DurationBand]:
    """By duration: the selection's merged histogram in the SLO's slow bands, an empty band at 0. None of
    them with nothing bad to group."""
    if not any_bad:
        return []
    return [DurationBand(**asdict(band)) for band in slow_bands(slo, whole.latency or {})]


# -- the request list -------------------------------------------------------------------


async def slo_bad_requests(
    tenant_id: str, slo: SloDefinition, pin: Pin, *, now: datetime, order: SpanOrder | None = None,
    limit: int = REQUEST_PAGE, operation: str | None = None, by_status: bool = False,
) -> RequestPage:
    """The stored requests the selected bars count as bad, newest or slowest first (the SLO's own order,
    ``definition.drill_defaults``, by default), at most ``limit``; with ``by_status``, By status from the
    same scan as their count. ``operation``: a named row of a whole service's SLO's By operation.

    ``matched`` is what the bars count of them, from the chart's rollups planned as the chart's were, and in
    a bucket still filling, its cell holding as_of counted to as_of as the breakdown's figures count it
    (``_to_as_of``), and none after it. The stored spans are chosen by the bars' own rule
    (``definition.bad_spans``, and the read's ``sli_set`` for entry spans), from where the bars began
    counting, on the request's own ``now``: when they can't cover ``matched``, ``limited_by`` says why. With
    nothing bad, or nothing of the selection held, no raw span is read.

    Raises DrillRequestError for a length no page has or an operation the breakdown doesn't name,
    DrillBusyError when the tenant's raw reads are all taken, TelemetryStoreUnavailableError, and
    TelemetryQueryLimitError when the store refuses a read as too costly. A count over its time isn't
    one: the list shows what it finds, ``uncounted``.
    """
    check_page(limit)
    defaults = drill_defaults(slo)
    order = order or defaults.order
    bad = bad_spans(slo)
    key, cells = await _list_cells(
        tenant_id, slo, pin, operation, defaults.rank, histograms=needs_latency([slo]) or order == SpanOrder.SLOWEST,
    )
    whole = merge_buckets(cells, pin.start)
    matched = sli_counts(slo, whole).bad
    traces = await traces_held(pin, now)
    window = raw_window(pin, traces)
    # In a bucket still filling, the rollups' cell holding as_of holds what ended after it too, until counted.
    width = bars_for(pin, pin.resolution).cell
    opened = await _open_cell(pin, width)
    past_as_of = opened is not None

    found: list[SpanRecord] = []
    count: SpanCount | None = SpanCount(spans=0, weight=0.0, heaviest=0.0, capped=False)
    if bad is not None and window is not None and matched > 0:
        query = SpanQuery(
            service_name=key.service_name, operation_name=key.operation_name,
            entry_only=whole.sli_set == SliSet.SERVED, start=window[0], end=window[1],
            errors_only=bad.errors_only, over_bucket=bad.over_bucket, weighted_only=True, order=order, limit=limit,
        )
        guided = await guide(
            tenant_id, key, query, window, cells, pin, weigh=lambda cell: sli_counts(slo, cell).bad,
            with_latency=needs_latency([slo]),
        )
        async with raw_slot(tenant_id):
            if opened is not None:
                open_start = floor_to(opened[0], width)
                rolled = merge_buckets([cell for cell in cells if to_utc(cell.start) == open_start], opened[0])
                counted = await _to_as_of(
                    tenant_id, query, opened, open_tail(pin, width), sli_counts(slo, rolled).bad, now=now,
                )
                if counted is not None:  # a cell after it holds only what ended after as_of
                    closed = [cell for cell in cells if to_utc(cell.start) < open_start]
                    matched, past_as_of = sli_counts(slo, merge_buckets(closed, pin.start)).bad + counted, False
            if matched > 0:
                count = await count_stored(tenant_id, query, by_status=by_status, now=now)
                found = await list_stored(tenant_id, query, guided, now=now)
    stored = stored_spans(count)
    # Nothing bad: there's nothing for the list to cover, however long ago it was. Where its count of the cell
    # holding as_of couldn't finish, matched holds what ended after it, which no reason explains.
    reasons = limited_by(traces, stored, matched, past_as_of=past_as_of) if matched > 0 else []
    return RequestPage(
        from_=pin.start,
        to=pin.end,
        as_of=pin.as_of,
        order=order,
        matched=matched,
        spans=[request_row(span) for span in found],
        stored=stored,
        groups=status_groups(count.groups if count is not None else None, matched, reasons) if by_status else None,
        traces=traces,
        limited_by=reasons,
        traces_link=_traces_link(key, pin, window, whole.sli_set, bad),
    )


async def _list_cells(
    tenant_id: str, slo: SloDefinition, pin: Pin, operation: str | None, rank: SliRank, *, histograms: bool,
) -> tuple[OperationKey, Sequence[SliBucket]]:
    """The cells a request list counts and is guided by, at read 1's cell, with the chart's plan: the SLO
    key's, or one named operation's of a whole service's SLO, counted by the service's rule as its By
    operation row is. Histograms only where the bad count or a slowest-first list needs them.

    Whether an operation is a named row only read 1 can say, so a named row's list (each "Show 20 more"
    too), and an operation it doesn't name, cost that rollup read again: one key's cells at most 51 rows a
    cell, and no turn at the gate."""
    key = slo_key(slo)
    bars = bars_for(pin, pin.resolution)
    if operation is None:
        found = (await telemetry_store.sli_series(
            tenant_id, [key], pin.start, pin.end, bars.cell, with_latency=histograms, with_p99=False,
            resolution=pin.resolution, from_range_start=True, lookup=True, now=pin.as_of,
        )).get(key)
        return key, found.buckets if found is not None else []
    if key.operation_name is not None:
        raise DrillRequestError("operation is for a whole service's SLO: this one is on a single operation")
    read = await _read_one(tenant_id, key, pin, bars, rank)
    named = next((row for row in read.operations if row.operation == operation), None)
    if named is None:
        raise DrillRequestError("operation must be one of the operations this selection's By operation names")
    return OperationKey(key.service_name, operation), named.buckets


async def count_stored(
    tenant_id: str, query: SpanQuery, *, by_status: bool = False, now: datetime,
) -> SpanCount | None:
    """The stored spans the list chooses from, by status with ``by_status``; None when the count ran out of
    its time, which is ``uncounted``, not a failed request: the list still shows what it finds."""
    try:
        return await telemetry_store.count_spans(
            tenant_id, query, by=SpanGroupBy.STATUS if by_status else None, now=now,
        )
    except TelemetryQueryLimitError:
        return None


def stored_spans(count: SpanCount | None) -> StoredSpans:
    """What the count found, as a request list says it: both None when it ran out of its time."""
    if count is None:
        return StoredSpans(spans=None, weight=None)
    return StoredSpans(spans=count.spans, weight=count.weight, capped=count.capped)


async def guide(
    tenant_id: str, key: OperationKey, query: SpanQuery, window: tuple[datetime, datetime], cells: Sequence[SliBucket],
    pin: Pin, *, weigh: Callable[[SliBucket], float], all_spans: bool = False, with_latency: bool = False,
) -> SpanQuery:
    """Where a list's first read looks: ``query``, over ``window``, narrowed to where the rollup's cells of
    ``key``, at By time's cell, say its newest or slowest ``limit`` are, so that many found there are the
    window's own (``list_stored``). Rollup reads only, as lookups, so it takes no turn at the gate.

        newest   from the cell where ``weigh`` (the list's population in a cell), added up newest first,
                 reaches the limit (``drill.newest_range``). A whole service's spans can't be read in time
                 order across its operations, so where that cell is wider than a minute, its minutes are
                 read too (counts only, unless ``weigh`` needs histograms: ``with_latency``), and the list
                 reads from the minute they say (``drill.split_cell``), not from the cell's hour or day
        slowest  above the histogram bucket the cells wholly inside the window need (``drill.slowest_bucket``):
                 their spans are the window's, so that many lie above it. With no such cell, above the
                 list's own bucket: one read of the whole window

    In a bucket still filling, the last cell counts spans that ended after as_of (``drill.after_as_of``),
    which the window doesn't hold: it weighs nothing for newest, and isn't wholly inside for slowest, so the
    cells never promise more than the window holds.

    A failures list slowest first is guided by every request's histogram, as the rollups keep none of the
    failures alone: where the failures aren't among the slowest requests, its first read comes up short,
    a read above a high bucket, and the whole window is read after it.
    """
    width, late = bars_for(pin, pin.resolution).cell, after_as_of(pin)

    def ends_inside(cell: SliBucket) -> bool:
        """Every span the cell counts ended by the window's end: all but a live bucket's last cell."""
        return late is None or to_utc(cell.start) + width <= window[1]

    if query.order == SpanOrder.SLOWEST:
        # The first cell counts from the selection's start, which can be inside it.
        held = [cell for cell in cells if max(to_utc(cell.start), pin.start) >= window[0] and ends_inside(cell)]
        above = slowest_bucket(merge_buckets(held, window[0]).latency or {}, query.limit, query.over_bucket)
        return query.model_copy(update={"over_bucket": above})
    weighed = [(to_utc(cell.start), weigh(cell) if ends_inside(cell) else 0.0) for cell in cells]
    reached = newest_cell(weighed, query.limit)
    if reached is not None and key.operation_name is None and width > MINUTE:
        start, end = max(reached, window[0]), min(reached + width, pin.end)
        if start < end:
            found = (await telemetry_store.sli_series(
                tenant_id, [key], start, end, MINUTE, with_latency=with_latency, with_p99=False, all_spans=all_spans,
                resolution=MINUTE, from_range_start=True, lookup=True, now=pin.as_of,
            )).get(key)
            minutes = [(bucket.start, weigh(bucket)) for bucket in (found.buckets if found is not None else [])]
            weighed = split_cell(weighed, reached, minutes)
    start, _ = newest_range(window, weighed, query.limit)
    return query.model_copy(update={"start": start})


async def list_stored(tenant_id: str, query: SpanQuery, guided: SpanQuery, *, now: datetime) -> list[SpanRecord]:
    """The newest or slowest ``query.limit`` stored spans of ``query``'s window, read first where ``guide``
    says they are (``guided``): that many found there are the window's own. Sampled spans weigh more than
    one, and a span the bars counted may not be stored, so a read that comes up short is made once more over
    the whole window, on what's left of DRILL_SPANS_SECONDS."""
    clock = asyncio.get_running_loop()
    deadline = clock.time() + DRILL_SPANS_SECONDS
    found = await telemetry_store.find_spans(tenant_id, guided, now=now, budget=DRILL_SPANS_SECONDS)
    if len(found) >= query.limit or guided == query:
        return found
    left = deadline - clock.time()
    if left < 0.001:
        raise TelemetryQueryLimitError("the request list ran out of its time between its two reads")
    return await telemetry_store.find_spans(tenant_id, query, now=now, budget=left)


def _traces_link(
    key: OperationKey, pin: Pin, window: tuple[datetime, datetime] | None, sli_set: SliSet, bad: BadSpans | None,
) -> TracesLink:
    """Open in Traces on the list's own population, from where the list reads (``link_from``): the errors
    tab, or the slow tab at the SLO's own threshold, the number its user set ("Min Duration: 800 ms"), not
    the top of its histogram bucket (806.9) that the bars and the list count above. So the slow tab can
    also hold the few requests just over the threshold that its bucket counts as under it, which the
    SLO page's precision note explains. An SLO that can't be measured counts nothing bad, and the panel
    offers no link for it."""
    threshold = bad.threshold_ms if bad is not None else None
    return TracesLink(
        service=key.service_name,
        operation=key.operation_name,
        entry="served" if sli_set == SliSet.SERVED else None,
        tab="slow" if threshold is not None else "errors",
        min_duration=threshold,
        from_=link_from(pin, window),
        to=link_to(pin),
    )


def link_from(pin: Pin, window: tuple[datetime, datetime] | None) -> datetime:
    """Where Open in Traces starts: where the list reads (``drill.raw_window``), so the Traces tab holds no
    span the bars didn't count, before an hourly bar's first held hour, and never asks for more than the 7
    days it lists. The selection's start when nothing of it is held, and the panel offers no link."""
    return window[0] if window is not None else pin.start


def link_to(pin: Pin) -> datetime:
    """Where Open in Traces ends: where the list stops reading (``drill.raw_end``), never past the chart's
    as_of, so the Traces tab holds no span that ended after a bucket still filling was drawn, and with
    ``link_from`` exactly the spans the list reads."""
    return raw_end(pin)
