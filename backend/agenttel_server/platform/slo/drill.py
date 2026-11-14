"""A selection of an SLO chart's bars, broken down (GET /api/slos/{id}/breakdown).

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
float order (``drill.same_count``). What's bad, how operations rank and what the bad requests are
grouped by come from ``definition``: nothing here asks what kind of SLO it has. By status isn't here:
status codes are only on stored spans, so it comes with the request list.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import asdict
from datetime import datetime

from agenttel_server.models.drill import (
    DrillByTime,
    DrillOperations,
    DrillRule,
    DurationBand,
    OperationRow,
    OtherOperations,
    SloBreakdown,
    SloDrillBar,
    SloFigures,
)
from agenttel_server.models.slo import SloDefinition, SloSeriesBucket
from agenttel_server.models.telemetry_store import OperationKey, SliBreakdown, SliBucket
from agenttel_server.platform.drill import (
    BarPlan,
    Pin,
    bars_for,
    held_traces,
    merge_buckets,
    minute_bars,
    regroup,
    same_count,
)
from agenttel_server.platform.retention import retention_policy
from agenttel_server.platform.slo.charts import series_bucket
from agenttel_server.platform.slo.definition import (
    bad_spans,
    drill_defaults,
    sli_counts,
    slow_bands,
)
from agenttel_server.platform.slo.reads import slo_key
from agenttel_server.platform.telemetry_store import telemetry_store
from agenttel_server.platform.telemetry_store.series import MINUTE

logger = logging.getLogger(__name__)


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
    read = await telemetry_store.sli_breakdown(
        tenant_id, key, pin.start, pin.end, bars.cell, resolution=pin.resolution, rank=defaults.rank, now=pin.as_of,
    )
    whole = merge_buckets(read.series.buckets, pin.start)
    figures = series_bucket(slo, whole)
    any_bad = figures.bad > 0
    cells, bars = await _by_time_cells(tenant_id, slo, key, pin, read.series.buckets, bars, whole)
    bad = bad_spans(slo)
    held_from = await telemetry_store.sli_held_from(pin.resolution, now=pin.as_of)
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
        traces=held_traces(pin, await telemetry_store.span_retention_horizon(now=now), counted_from=held_from),
        activity_from=kept_from if kept_from is not None and kept_from > pin.start else None,
        slo_updated_at=slo.updated_at,
    )


async def _by_time_cells(
    tenant_id: str, slo: SloDefinition, key: OperationKey, pin: Pin, cells: Sequence[SliBucket], bars: BarPlan,
    whole: SliBucket,
) -> tuple[Sequence[SliBucket], BarPlan]:
    """By time's cells and the bars they make: read 1's, or, inside an hourly chart's selection, minutes
    from a second read where the store holds them for the whole selection and it ends on the hour
    (``drill.minute_bars``). Those count what the chart's hours did, and are kept only if they add up to
    the figures; else By time stays in hours, and the difference is logged."""
    if pin.resolution == MINUTE:
        return cells, bars
    finer = minute_bars(pin, await telemetry_store.sli_held_from(MINUTE, now=pin.as_of))
    if finer is None:
        return cells, bars
    found = (await telemetry_store.sli_series(
        tenant_id, [key], pin.start, pin.end, finer.cell, with_latency=True, resolution=MINUTE, now=pin.as_of,
    )).get(key)
    minutes = found.buckets if found is not None else []
    in_minutes = merge_buckets(minutes, pin.start)
    pairs = (
        (in_minutes.total, whole.total), (in_minutes.errors, whole.errors),
        (sli_counts(slo, in_minutes).bad, sli_counts(slo, whole).bad),
    )
    if all(same_count(a, b) for a, b in pairs):
        return minutes, finer
    logger.warning(
        "SLO %s: minutes over [%s, %s) counted (requests, errors, bad) %s, its hours %s: By time stays in hours",
        slo.id, pin.start.isoformat(), pin.end.isoformat(), [a for a, _ in pairs], [b for _, b in pairs],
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
