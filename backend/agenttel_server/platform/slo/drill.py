"""A selection of an SLO chart's bars, broken down (GET /api/slos/{id}/breakdown), and the stored
requests behind them (GET /api/slos/{id}/bad-requests).

    pin (platform/drill.parse_pin)
      │
      ▼  read 1: sli_breakdown of the SLO's key with the chart's plan (now=as_of, its resolution),
      │  at By time's cell: the cells the chart's bars are made of, split by operation
      ├─▶ figures        every cell added up, as the chart draws a bucket (charts.series_bucket)
      ├─▶ By time        the cells as bars (drill.regroup); inside an hourly chart's selection of under 60
      │                  hours, read 2 in minutes, kept only when it adds up to the figures
      ├─▶ By operation   a whole service's SLO: the store's ranked rows and the others, by the SLO's rule
      ├─▶ By duration    a latency SLO: definition.slow_bands of the merged histogram
      └─▶ traces, activity_from: what the request list and the audit log still hold, on the request's clock

Every section comes from read 1's cells, so each adds up to ``figures.bad`` by construction, within
float order (``drill.same_count``). Every rollup read here is a lookup (sli_breakdown, and sli_series with
``lookup=True``): whoever waits on the panel can move on, and the store stops it at its lookup limit. What's bad, how operations rank and what the bad requests are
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
      ├─▶ one turn at the gate (drill.raw_slot): count_spans, by status with group=status, then find_spans
      │   where the guide says, and once more over the whole window if short; with group=status in a
      │   bucket still filling, a count of what its cells hold after as_of too (drill.after_as_of)
      └─▶ limited_by: why the stored spans can't cover matched; By status's rest goes under the first
          reason, less that count, which no reason explains

The service page's breakdown and request list (platform/service_drill.py) read through the same
helpers, each told by its caller what it counts: by_time_cells, traces_held, guide, count_stored and
list_stored.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from dataclasses import asdict
from datetime import datetime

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
from agenttel_server.platform.telemetry_store import TelemetryQueryLimitError, telemetry_store
from agenttel_server.platform.telemetry_store.base import DRILL_SPANS_SECONDS
from agenttel_server.platform.telemetry_store.series import MINUTE, to_utc

logger = logging.getLogger(__name__)


async def _read_one(tenant_id: str, key: OperationKey, pin: Pin, bars: BarPlan, rank: SliRank) -> SliBreakdown:
    """Read 1: the key's cells with the chart's plan, at By time's cell, split by operation. The breakdown
    and a request list for one of its named operations read the same, so they name the same rows."""
    return await telemetry_store.sli_breakdown(
        tenant_id, key, pin.start, pin.end, bars.cell, resolution=pin.resolution, rank=rank, now=pin.as_of,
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
    chart's was, and a second, in minutes, only for By time inside an hourly chart.

    ``now`` is the request's own clock (the held clock): which raw spans a request list can still read,
    and how far back the audit log reaches. What the figures count is the pin's (its as_of).

    Raises ``TelemetryStoreUnavailableError`` when the store can't answer, and
    ``TelemetryQueryLimitError`` when it refuses the read as too costly.
    """
    key = slo_key(slo)
    defaults = drill_defaults(slo)
    bars = bars_for(pin, pin.resolution)
    read = await _read_one(tenant_id, key, pin, bars, defaults.rank)
    whole = merge_buckets(read.series.buckets, pin.start)
    figures = series_bucket(slo, whole)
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
            bars=[
                SloDrillBar(**series_bucket(slo, bar.bucket).model_dump(), end=bar.end)
                for bar in regroup(cells, pin, bars)
            ],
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
        lookup=True, now=pin.as_of,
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

    ``matched`` is what the bars count of them, from the chart's rollups planned as the chart's were. The
    stored spans are chosen by the bars' own rule (``definition.bad_spans``, and the read's ``sli_set``
    for entry spans), from where the bars began counting, on the request's own ``now``: when they can't
    cover ``matched``, ``limited_by`` says why. With nothing bad, or nothing of the selection held, no raw
    span is read.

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

    found: list[SpanRecord] = []
    count: SpanCount | None = SpanCount(spans=0, weight=0.0, heaviest=0.0, capped=False)
    late: SpanCount | None = None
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
        tail = after_as_of(pin) if by_status else None
        async with raw_slot(tenant_id):
            count = await count_stored(tenant_id, query, by_status=by_status, now=now)
            if tail is not None:
                after = query.model_copy(update={"start": tail[0], "end": tail[1]})
                late = await count_stored(tenant_id, after, now=now)
            found = await list_stored(tenant_id, query, guided, now=now)
    stored = stored_spans(count)
    # Nothing bad: there's nothing for the list to cover, however long ago it was.
    reasons = limited_by(traces, stored, matched, in_progress=pin.in_progress) if matched > 0 else []
    # By status's rest is what a reason explains: never the spans a bucket still filling's rollups count after
    # as_of, which the list stops before (a tail its count ran out of time on stays in). limited_by compares
    # with matched only for a closed bucket, which has none.
    drawn = matched - (late.weight if late is not None else 0.0)
    return RequestPage(
        from_=pin.start,
        to=pin.end,
        as_of=pin.as_of,
        order=order,
        matched=matched,
        spans=[request_row(span) for span in found],
        stored=stored,
        groups=status_groups(count.groups if count is not None else None, drawn, reasons) if by_status else None,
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
            resolution=pin.resolution, lookup=True, now=pin.as_of,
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
        held = [cell for cell in cells if to_utc(cell.start) >= window[0] and ends_inside(cell)]
        above = slowest_bucket(merge_buckets(held, window[0]).latency or {}, query.limit, query.over_bucket)
        return query.model_copy(update={"over_bucket": above})
    weighed = [(to_utc(cell.start), weigh(cell) if ends_inside(cell) else 0.0) for cell in cells]
    reached = newest_cell(weighed, query.limit)
    if reached is not None and key.operation_name is None and width > MINUTE:
        start, end = max(reached, window[0]), min(reached + width, pin.end)
        if start < end:
            found = (await telemetry_store.sli_series(
                tenant_id, [key], start, end, MINUTE, with_latency=with_latency, with_p99=False, all_spans=all_spans,
                resolution=MINUTE, lookup=True, now=pin.as_of,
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
