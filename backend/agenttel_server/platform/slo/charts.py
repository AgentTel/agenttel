"""What the SLO page draws over time, from batched reads of the SLI series.

    chart_step(range)       the page's ranges have fixed steps; any other range gets the
                            finest of those steps that keeps it to MAX_BUCKETS
    chart_series(...)       one bucket per step: counts, SLI, burn rate, p99 (one store read)
    budget_history(...)     the budget as of each step over the SLO window, then as of now

    budget at a past time t  ◀── rolling window [t − W, t), correction windows removed
    budget as of now         ◀── read_slos + window_budget: what GET /budget reports

        one read at the step  [ ───── W ───── ][ ───── W ───── ]now
        point at boundary e        ◀──── sum over W ───▶ e

A past point's sum comes from prefix sums over that one read, never a query per point.
What counts as bad comes from ``definition.sli_counts``, whatever the kind of SLO.

Both read the telemetry, whenever the SLO was created, as GET /budget does. What's
counted can't reach further back than the store does: a past point whose window starts
before the store's coverage is computed over what's held, as the last point is, and
marked ``partial``. It's null only when its window has no requests left to count.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta, timezone

from agenttel_server.models.slo import (
    BudgetHistoryPoint,
    SloBudgetHistory,
    SloDefinition,
    SloSeries,
    SloSeriesBucket,
)
from agenttel_server.models.telemetry_store import SliBucket
from agenttel_server.platform.slo.definition import sli_counts
from agenttel_server.platform.slo.measure import window_budget
from agenttel_server.platform.slo.reads import (
    CURRENT,
    RunningCounts,
    bucket_burn,
    correction_parts,
    counted_range,
    covered_from,
    is_cut_short,
    read_slos,
    slo_series,
)
from agenttel_server.platform.slo.windows import bad_ratio, budget_remaining, without
from agenttel_server.platform.telemetry_store.series import HOUR, MINUTE, floor_to, plan_series
from agenttel_server.platform.time_range import CLOCK_SKEW, TimeRange

DAY = timedelta(days=1)
# The time control's ranges and their steps.
RANGE_STEPS: dict[timedelta, timedelta] = {
    HOUR: MINUTE,
    timedelta(hours=6): timedelta(minutes=5),
    timedelta(hours=24): timedelta(minutes=15),
    timedelta(days=7): HOUR,
    timedelta(days=30): timedelta(hours=6),
    timedelta(days=90): DAY,
}
MAX_BUCKETS = 400


def chart_step(duration: timedelta) -> timedelta:
    """The step for a range this long; the store may round it up for an old range."""
    for page_range, step in RANGE_STEPS.items():
        if abs(duration - page_range) <= CLOCK_SKEW:
            return step
    for step in RANGE_STEPS.values():
        if duration / step <= MAX_BUCKETS:
            return step
    return DAY


def series_bucket(slo: SloDefinition, bucket: SliBucket) -> SloSeriesBucket:
    """A bucket as the SLO's charts draw it: its counts, what's bad by ``sli_counts``, the SLI and burn
    rate rounded, and the p99 to read (none for an SLO that can't be measured). A drill-down's figures
    and bars are their buckets through this too, so they read as the chart's bars do."""
    counts = sli_counts(slo, bucket)
    ratio = bad_ratio(counts)
    burn = bucket_burn(slo, bucket)
    return SloSeriesBucket(
        start=bucket.start,
        total=bucket.total,
        errors=bucket.errors,
        bad=counts.bad,
        sli=round(1.0 - ratio, 6) if ratio is not None else None,
        burn_rate=round(burn, 4) if burn is not None else None,
        p99_ms=round(bucket.latency_p99_ms, 2) if bucket.latency_p99_ms is not None and not slo.unmeasurable_reason else None,
    )


async def chart_series(tenant_id: str, slo: SloDefinition, time_range: TimeRange) -> SloSeries:
    """The SLO's series over the range, in one store read. Every bucket is there, oldest
    first; the last is still filling up when ``to`` is now. ``from`` and ``to`` come back as
    what was counted (``counted_range``), and ``covered_from`` says when the store holds
    only part of it. ``as_of``, ``step_seconds`` and ``resolution_seconds`` are the plan the
    store read with: a drill-down planned with them counts what the buckets counted.

    Raises ``TelemetryStoreUnavailableError`` when the store can't answer.
    """
    start, end = time_range.start, time_range.end
    # The clock the range was parsed against: "7d" is then 7 days back from the now its read plans against.
    now = time_range.now or datetime.now(timezone.utc)
    step = chart_step(end - start)
    found = (await slo_series(tenant_id, [slo], start, end, step, now=now)).get(slo.id)
    plan = found if found is not None else plan_series(start, end, step, now=now)
    counted_from, counted_to = counted_range(found, start, end, now)
    return SloSeries(
        slo_id=slo.id,
        from_=counted_from,
        to=counted_to,
        step_seconds=int(plan.step.total_seconds()),
        resolution_seconds=int(plan.resolution.total_seconds()),
        as_of=now,
        slo_updated_at=slo.updated_at,
        covered_from=await covered_from(counted_from, now),
        buckets=[series_bucket(slo, b) for b in found.buckets] if found else [],
    )


async def budget_history(tenant_id: str, slo: SloDefinition, now: datetime) -> SloBudgetHistory:
    """The SLO's budget as of each step over its window, oldest first, the last point as
    of ``now``. A point whose window starts before what the store holds is computed over what's
    held and marked ``partial`` (``covered_from`` on the result says from when). A point is
    None ("No data") only when its window has no requests left to count. ``as_of`` is ``now``:
    the past points' read planned against it, at ``resolution_seconds``.

    Store reads: one for the past points, two for the point as of now (the SLO window and
    the last hour), and two per correction window. Raises
    ``TelemetryStoreUnavailableError`` when the store can't answer.
    """
    from agenttel_server.platform.storage import storage

    window = timedelta(days=slo.window_days)
    step = chart_step(window)
    read_from = now - window - window
    series = (await slo_series(tenant_id, [slo], read_from, now, step, now=now, with_p99=False)).get(slo.id)
    corrections = await storage.list_correction_windows(slo.id, ending_after=read_from)
    plan = series if series is not None else plan_series(read_from, now, step, now=now)
    step = plan.step

    held_from = await covered_from(read_from, now)
    running = RunningCounts(slo, series.buckets if series else [])
    excluded = await correction_parts(tenant_id, slo, corrections, read_from, now, now=now)
    points, cut_short = _rolling_points(slo, running, excluded, now, window, step, held_from)

    # As of now: the very reads and rule GET /budget's figure comes from, including its
    # coverage. The figure stands over what the store holds, and says from when.
    reading = (await read_slos(tenant_id, [slo], now, {CURRENT}, corrections=corrections))[slo.id]
    budget = window_budget(slo, reading)
    points.append(BudgetHistoryPoint(
        at=now,
        budget_remaining=budget.budget_remaining if budget.has_data else None,
        partial=reading.covered_from is not None,
    ))
    return SloBudgetHistory(
        slo_id=slo.id,
        window_days=slo.window_days,
        step_seconds=int(step.total_seconds()),
        resolution_seconds=int(plan.resolution.total_seconds()),
        as_of=now,
        covered_from=reading.covered_from or (held_from if cut_short else None),
        points=points,
    )


def _rolling_points(
    slo: SloDefinition, running: RunningCounts, excluded: Sequence[RunningCounts], now: datetime,
    window: timedelta, step: timedelta, held_from: datetime | None,
) -> tuple[list[BudgetHistoryPoint], bool]:
    """An SLO's past points: the rolling window ending at each boundary, over what's held of it,
    and whether the store's coverage cut any of them short."""
    points: list[BudgetHistoryPoint] = []
    cut_short = False
    # The bucket the store's coverage starts in holds part of its step; before it, nothing.
    first_held = floor_to(held_from, step) if held_from is not None else None
    for start in running.starts:
        at = start + step
        if not now - window < at < now:
            continue
        lo = at - window
        partial = held_from is not None and is_cut_short(held_from, lo)
        cut_short = cut_short or partial
        if first_held is not None:
            lo = max(lo, first_held)
        counts = without(running.over(lo, at), [part.over(lo, at) for part in excluded])
        points.append(BudgetHistoryPoint(
            at=at, budget_remaining=_rounded(budget_remaining(counts, slo.objective)), partial=partial,
        ))
    return points, cut_short


def _rounded(remaining: float | None) -> float | None:
    return round(remaining, 4) if remaining is not None else None
