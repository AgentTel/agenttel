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
Latency SLOs keep their budget's rule at every point: the hour before it, p99 against
the target. Both read the telemetry, whenever the SLO was created, as GET /budget does.
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Sequence
from datetime import datetime, timedelta
from itertools import accumulate

from agenttel_server.models.slo import (
    BudgetHistoryPoint,
    CorrectionWindow,
    SloBudgetHistory,
    SloDefinition,
    SloSeries,
    SloSeriesBucket,
    SloType,
)
from agenttel_server.models.telemetry_store import SliBucket
from agenttel_server.platform.slo.measure import window_budget
from agenttel_server.platform.slo.reads import bucket_burn, read_slos, slo_series
from agenttel_server.platform.slo.windows import (
    Counts,
    budget_remaining,
    error_ratio,
    latency_budget_remaining,
    without,
)
from agenttel_server.platform.telemetry_store.base import MAX_BUCKETS_PER_KEY
from agenttel_server.platform.telemetry_store.series import HOUR, MINUTE, floor_to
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


def _series_bucket(slo: SloDefinition, bucket: SliBucket) -> SloSeriesBucket:
    ratio = error_ratio(bucket)
    burn = bucket_burn(slo, bucket)
    return SloSeriesBucket(
        start=bucket.start,
        total=bucket.total,
        errors=bucket.errors,
        sli=round(1.0 - ratio, 6) if ratio is not None and slo.slo_type == SloType.AVAILABILITY else None,
        burn_rate=round(burn, 4) if burn is not None else None,
        p99_ms=round(bucket.latency_p99_ms, 2) if bucket.latency_p99_ms is not None else None,
    )


async def chart_series(tenant_id: str, slo: SloDefinition, time_range: TimeRange) -> SloSeries:
    """The SLO's series over the range, in one store read. Every bucket is there, oldest
    first: the first starts at or before ``from`` (buckets align to the step), the last
    is still filling up when ``to`` is now.

    Raises ``TelemetryStoreUnavailableError`` when the store can't answer.
    """
    start, end = time_range.start, time_range.end
    step = chart_step(end - start)
    found = (await slo_series(tenant_id, [slo], start, end, step)).get(slo.id)
    return SloSeries(
        slo_id=slo.id,
        from_=start,
        to=end,
        step_seconds=int((found.step if found else step).total_seconds()),
        buckets=[_series_bucket(slo, b) for b in found.buckets] if found else [],
    )


class _Running:
    """Counts over any [lo, hi) of a series' buckets, by prefix sums."""

    def __init__(self, buckets: Sequence[SliBucket]) -> None:
        self.starts = [b.start for b in buckets]
        self.totals = list(accumulate((b.total for b in buckets), initial=0.0))
        self.errors = list(accumulate((b.errors for b in buckets), initial=0.0))

    def over(self, lo: datetime, hi: datetime) -> Counts:
        i, j = bisect_left(self.starts, lo), bisect_left(self.starts, hi)
        return Counts(total=self.totals[j] - self.totals[i], errors=self.errors[j] - self.errors[i])


async def _corrected(
    tenant_id: str, slo: SloDefinition, corrections: Sequence[CorrectionWindow], start: datetime, end: datetime,
) -> list[_Running]:
    """One read per correction window overlapping the span, at the store's finest step:
    a correction starts and ends anywhere, so a point's window can't subtract coarser."""
    found: list[_Running] = []
    for correction in corrections:
        lo, hi = max(correction.start, start), min(correction.end, end)
        if hi <= lo:
            continue
        # The longest correction allowed (7 days) that starts mid-minute would be one
        # bucket over the store's limit: it loses its last part-minute in past points.
        hi = min(hi, floor_to(lo, MINUTE) + MAX_BUCKETS_PER_KEY * MINUTE)
        series = (await slo_series(tenant_id, [slo], lo, hi, MINUTE)).get(slo.id)
        if series:
            found.append(_Running(series.buckets))
    return found


async def budget_history(tenant_id: str, slo: SloDefinition, now: datetime) -> SloBudgetHistory:
    """The SLO's budget as of each step over its window, oldest first, the last point as
    of ``now``. A point whose window had no requests is None ("No data").

    Store reads: one for the past points, two for the point as of now (the SLO window and
    the last hour), and two per correction window. Raises
    ``TelemetryStoreUnavailableError`` when the store can't answer.
    """
    from agenttel_server.platform.storage import storage

    window = timedelta(days=slo.window_days)
    latency = slo.slo_type == SloType.LATENCY
    # A latency point reads its hour, so its boundaries are whole hours.
    step = max(chart_step(window), HOUR) if latency else chart_step(window)
    read_from = now - window - (HOUR if latency else window)
    series = (await slo_series(tenant_id, [slo], read_from, now, HOUR if latency else step)).get(slo.id)
    corrections = [] if latency else await storage.list_correction_windows(slo.id, ending_after=read_from)
    if not latency and series:
        step = series.step

    points: list[BudgetHistoryPoint] = []
    buckets = series.buckets if series else []
    if latency:
        for bucket in buckets:
            at = bucket.start + HOUR
            if now - window < at < now and at == floor_to(at, step):
                burn = bucket_burn(slo, bucket)
                remaining = latency_budget_remaining(burn) if burn is not None else None
                points.append(BudgetHistoryPoint(at=at, budget_remaining=_rounded(remaining)))
    else:
        running = _Running(buckets)
        excluded = await _corrected(tenant_id, slo, corrections, read_from, now)
        for bucket in buckets:
            at = bucket.start + step
            if now - window < at < now:
                counts = without(running.over(at - window, at), [part.over(at - window, at) for part in excluded])
                points.append(BudgetHistoryPoint(at=at, budget_remaining=_rounded(budget_remaining(counts, slo.target))))

    # As of now: the very reads and rule GET /budget's figure comes from.
    budget = window_budget(slo, (await read_slos(tenant_id, [slo], now, set(), corrections=corrections))[slo.id])
    points.append(BudgetHistoryPoint(at=now, budget_remaining=budget.budget_remaining if budget.has_data else None))
    return SloBudgetHistory(
        slo_id=slo.id, window_days=slo.window_days, step_seconds=int(step.total_seconds()), points=points,
    )


def _rounded(remaining: float | None) -> float | None:
    return round(remaining, 4) if remaining is not None else None
