"""What the SLO page draws over time, from batched reads of the SLI series.

    chart_step(range)       the page's ranges have fixed steps; any other range gets the
                            finest of those steps that keeps it to MAX_BUCKETS
    chart_series(...)       one bucket per step: counts, SLI, burn rate, p99 (one store read)
    budget_history(...)     the budget as of each step over the SLO window, then as of now
    budget_step(...)        how the budget came to one of those points: the same reads again,
                            with the history's now

    budget at a past time t  ◀── rolling window [t − W, t), correction windows removed
    budget as of now         ◀── read_slos + window_budget: what GET /budget reports

        one read at the step  [ ───── W ───── ][ ───── W ───── ]now
        point at boundary e        ◀──── sum over W ───▶ e

A past point's sum comes from prefix sums over that one read, never a query per point. So a
point is the one before it, plus the step that entered its window, less the step that left it.
What counts as bad comes from ``definition.sli_counts``, whatever the kind of SLO.

Both read the telemetry, whenever the SLO was created, as GET /budget does. What's
counted can't reach further back than the store does: a past point whose window starts
before the store's coverage is computed over what's held, as the last point is, and
marked ``partial``. It's null only when its window has no requests left to count.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from agenttel_server.models.slo import (
    BudgetCounts,
    BudgetHistoryPoint,
    BudgetStepEntered,
    BudgetStepPoint,
    SloBudgetHistory,
    SloBudgetStep,
    SloDefinition,
    SloSeries,
    SloSeriesBucket,
)
from agenttel_server.models.telemetry_store import SliBucket
from agenttel_server.platform.drill import SETTLE, DrillRequestError
from agenttel_server.platform.slo.definition import sli_counts
from agenttel_server.platform.slo.measure import window_budget
from agenttel_server.platform.slo.reads import (
    CURRENT,
    RunningCounts,
    SloReading,
    correction_parts,
    counted_range,
    counted_start,
    covered_from,
    is_cut_short,
    read_slos,
    slo_series,
)
from agenttel_server.platform.slo.windows import (
    Counts,
    allowed_bad,
    bad_ratio,
    budget_remaining,
    burn_rate,
    enough_requests,
    without,
)
from agenttel_server.platform.telemetry_store.series import (
    HOUR,
    MINUTE,
    ceil_to,
    floor_to,
    plan_series,
)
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


def series_bucket(slo: SloDefinition, bucket: SliBucket, counts: Counts | None = None) -> SloSeriesBucket:
    """A bucket as the SLO's charts draw it: its counts, what's bad by ``sli_counts``, the SLI and burn
    rate rounded, and the p99 to read (none for an SLO that can't be measured). A drill-down's figures
    and bars are their buckets through this too, so they read as the chart's bars do. ``counts``: its
    requests and bad ones where its own histogram can't say, a drill-down's bucket still filling counted
    in part from stored spans (slo/drill.py)."""
    counts = sli_counts(slo, bucket) if counts is None else counts
    ratio = bad_ratio(counts)
    burn = burn_rate(counts, slo.objective)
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
    first; the last is still filling up when ``to`` is now, and the first counts from where the
    range starts, not from its own start: the buckets add up to what a budget over the same range
    counts. ``from`` and ``to`` come back as what was counted (``counted_range``), and ``covered_from`` says when the store holds
    only part of it. ``as_of``, ``step_seconds`` and ``resolution_seconds`` are the plan the
    store read with: a drill-down planned with them counts what the buckets counted.
    ``settle_seconds`` is how long a closed bucket can still take late spans (``SETTLE``).

    Raises ``TelemetryStoreUnavailableError`` when the store can't answer.
    """
    start, end = time_range.start, time_range.end
    # The clock the range was parsed against: "7d" is then 7 days back from the now its read plans against.
    now = time_range.now or datetime.now(timezone.utc)
    step = chart_step(end - start)
    found = (await slo_series(tenant_id, [slo], start, end, step, now=now, from_range_start=True)).get(slo.id)
    plan = found if found is not None else plan_series(start, end, step, now=now)
    counted_from, counted_to = counted_range(found, start, end, now, from_range_start=True)
    return SloSeries(
        slo_id=slo.id,
        from_=counted_from,
        to=counted_to,
        step_seconds=int(plan.step.total_seconds()),
        resolution_seconds=int(plan.resolution.total_seconds()),
        as_of=now,
        settle_seconds=int(SETTLE.total_seconds()),
        slo_updated_at=slo.updated_at,
        covered_from=await covered_from(start, now),
        buckets=[series_bucket(slo, b) for b in found.buckets] if found else [],
    )


async def budget_history(tenant_id: str, slo: SloDefinition, now: datetime) -> SloBudgetHistory:
    """The SLO's budget as of each step over its window, oldest first, the last point as
    of ``now``. A point whose window starts before what the store holds is computed over what's
    held and marked ``partial`` (``covered_from`` on the result says from when). A point is
    None ("No data") only when its window has fewer than 5 requests left to count
    (windows.enough_requests). ``as_of`` is ``now``: the past points' read planned against it,
    at ``resolution_seconds``.

    Store reads: one for the past points, two for the point as of now (the SLO window and
    the last hour), and two per correction window. Raises
    ``TelemetryStoreUnavailableError`` when the store can't answer.
    """
    reads = await _budget_reads(tenant_id, slo, now)
    past = _past_points(slo, reads)
    points = [
        BudgetHistoryPoint(at=point.at, budget_remaining=point.budget_remaining, partial=point.partial)
        for point in [*past, _point_now(slo, reads)]
    ]
    cut_short = any(point.partial for point in past)
    return SloBudgetHistory(
        slo_id=slo.id,
        window_days=slo.window_days,
        step_seconds=int(reads.step.total_seconds()),
        resolution_seconds=int(reads.resolution.total_seconds()),
        as_of=now,
        covered_from=reads.reading.covered_from or (reads.held_from if cut_short else None),
        points=points,
    )


async def budget_step(tenant_id: str, slo: SloDefinition, at: datetime, as_of: datetime) -> SloBudgetStep:
    """How the burndown came to its point at ``at``, from the budget history's own reads made again
    with its ``as_of`` as their now (``_budget_reads``): what a click on that point explains.

        after     the point at ``at``, exactly as the history drew it, with its window's counts
        before    the point a step earlier; None for the first
        step      what [at − step, at) brought into the window, corrections kept, and how much of
                  it correction windows take out
        leaving   what left the window's start over [at − step − W, at − W), correction windows
                  removed, clipped to what's held as the points are

    For a past point, total and bad alike, since each is a difference of the same prefix sums:

        after = before + (step − step.corrected_out) − leaving

    The point as of now (``at`` == ``as_of``) is GET /budget's reading, from another read: its step
    runs from the point before it to ``as_of``, and nothing is said to leave (``leaving`` None).

    Raises DrillRequestError when ``at`` is none of the history's points, before any read when it can't be
    one (``_could_be_a_point``), and ``TelemetryStoreUnavailableError`` when the store can't answer.
    """
    if not _could_be_a_point(slo, at, as_of):
        raise DrillRequestError("at must be one of the budget history's points, as its response gave it")
    reads = await _budget_reads(tenant_id, slo, as_of)
    past = _past_points(slo, reads)
    last = at == as_of
    leaving: Counts | None = None
    if last:
        before = past[-1] if past else None
        after = _point_now(slo, reads)
        # The point before it, or where it would be: the start of the step as_of ends.
        entered_from = before.at if before is not None else ceil_to(as_of, reads.step) - reads.step
    else:
        found = next((i for i, point in enumerate(past) if point.at == at), None)
        if found is None:
            raise DrillRequestError("at must be one of the budget history's points, as its response gave it")
        before, after = (past[found - 1] if found else None), past[found]
        entered_from = at - reads.step
        leaving = reads.counts(reads.held(at - reads.step - reads.window), reads.held(at - reads.window))
    entered = reads.running.over(entered_from, after.at)
    removed = [part.over(entered_from, after.at) for part in reads.excluded]
    return SloBudgetStep(
        at=after.at,
        as_of=as_of,
        window_days=slo.window_days,
        step_seconds=int(reads.step.total_seconds()),
        last=last,
        before=_step_point(slo, before) if before is not None else None,
        after=_step_point(slo, after),
        step=BudgetStepEntered(
            total=entered.total,
            bad=entered.bad,
            corrected_out=BudgetCounts(
                total=sum((c.total for c in removed), 0.0), bad=sum((c.bad for c in removed), 0.0),
            ),
        ),
        leaving=BudgetCounts(total=leaving.total, bad=leaving.bad) if leaving is not None else None,
    )


def _could_be_a_point(slo: SloDefinition, at: datetime, as_of: datetime) -> bool:
    """Whether ``at`` can be one of the burndown's points as of ``as_of``, without reading anything: the last
    one, at ``as_of``, or a past one inside the window on its step's grid. A readable window's step is whole
    hours (1 h, 6 h or 1 d), which the history's hourly read keeps as it is, so no point is refused here;
    the reads still say which of these the history has."""
    if at == as_of:
        return True
    window = timedelta(days=slo.window_days)
    return as_of - window < at < as_of and floor_to(at, chart_step(window)) == at


@dataclass(frozen=True)
class _BudgetReads:
    """What the burndown's points are counted from, all read as of ``now``: the SLI series over two
    SLO windows at the chart's step (``running``), the correction windows' parts (``excluded``),
    where the store's coverage starts when that cuts the read short (``held_from``), and the reading
    as of now that GET /budget's figure comes from."""

    now: datetime
    window: timedelta
    step: timedelta
    resolution: timedelta
    running: RunningCounts
    excluded: list[RunningCounts]
    held_from: datetime | None
    reading: SloReading

    def held(self, t: datetime) -> datetime:
        """``t``, or the start of the step the store's coverage starts in when that's later: that step
        holds part of its time, and before it nothing is held."""
        return t if self.held_from is None else max(t, floor_to(self.held_from, self.step))

    def counts(self, lo: datetime, hi: datetime) -> Counts:
        """The SLO's counts over [lo, hi) of the series, correction windows removed."""
        return without(self.running.over(lo, hi), [part.over(lo, hi) for part in self.excluded])


@dataclass(frozen=True)
class _Point:
    """A burndown point: the budget left as of ``at`` and the window's counts it comes from, correction
    windows removed. ``partial``: the store doesn't hold all of that window."""

    at: datetime
    counts: Counts
    budget_remaining: float | None
    partial: bool


async def _budget_reads(tenant_id: str, slo: SloDefinition, now: datetime) -> _BudgetReads:
    """Every read behind the burndown as of ``now``, the store planning each against it."""
    from agenttel_server.platform.storage import storage

    window = timedelta(days=slo.window_days)
    step = chart_step(window)
    read_from = now - window - window
    series = (await slo_series(tenant_id, [slo], read_from, now, step, now=now, with_p99=False)).get(slo.id)
    corrections = await storage.list_correction_windows(slo.id, ending_after=read_from)
    plan = series if series is not None else plan_series(read_from, now, step, now=now)
    held_from = await covered_from(read_from, now)
    excluded = await correction_parts(
        tenant_id, slo, corrections, await counted_start(read_from, now, now), now, now=now,
    )
    # As of now: the very reads and rule GET /budget's figure comes from, including its
    # coverage. The figure stands over what the store holds, and says from when.
    reading = (await read_slos(tenant_id, [slo], now, {CURRENT}, corrections=corrections))[slo.id]
    return _BudgetReads(
        now=now, window=window, step=plan.step, resolution=plan.resolution,
        running=RunningCounts(slo, series.buckets if series else []), excluded=excluded, held_from=held_from,
        reading=reading,
    )


def _past_points(slo: SloDefinition, reads: _BudgetReads) -> list[_Point]:
    """An SLO's past points: the rolling window ending at each boundary, over what's held of it."""
    points: list[_Point] = []
    for start in reads.running.starts:
        at = start + reads.step
        if not reads.now - reads.window < at < reads.now:
            continue
        lo = at - reads.window
        partial = reads.held_from is not None and is_cut_short(reads.held_from, lo)
        counts = reads.counts(reads.held(lo), at)
        points.append(_Point(
            at=at, counts=counts, budget_remaining=_rounded(_floored_budget(counts, slo.objective)), partial=partial,
        ))
    return points


def _point_now(slo: SloDefinition, reads: _BudgetReads) -> _Point:
    """The point as of now: GET /budget's figure, over what the store holds of the window."""
    budget = window_budget(slo, reads.reading)
    return _Point(
        at=reads.now,
        counts=reads.reading.slo_window,
        budget_remaining=budget.budget_remaining if budget.has_data else None,
        partial=reads.reading.covered_from is not None,
    )


def _step_point(slo: SloDefinition, point: _Point) -> BudgetStepPoint:
    return BudgetStepPoint(
        at=point.at,
        budget_remaining=point.budget_remaining,
        total=point.counts.total,
        bad=point.counts.bad,
        # As GET /budget gives it.
        allowed_bad=round(allowed_bad(point.counts.total, slo.objective), 3),
        partial=point.partial,
    )


def _floored_budget(counts: Counts, objective: float) -> float | None:
    """A past point's budget, None ("No data") under MIN_REQUESTS requests, as GET /budget's is."""
    return budget_remaining(counts, objective) if enough_requests(counts) else None


def _rounded(remaining: float | None) -> float | None:
    return round(remaining, 4) if remaining is not None else None
