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
A latency SLO has no rolling budget: its rule is an hour's p99 against the target, so a
point is the worst hour of the step ending at it, and every hour is in one point:

        hourly read    [h][h][h][h][h][h]│[h][h][h][h][h]now
        points                  worst ──▶ e        worst ──▶ tail ──▶ now (GET /budget's)

Both read the telemetry, whenever the SLO was created, as GET /budget does. What's
counted can't reach further back than the store does: a past point whose window starts
before the store's coverage is null, never a full budget over the part left.
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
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
from agenttel_server.platform.slo.reads import (
    bucket_burn,
    counted_range,
    covered_from,
    read_slos,
    slo_series,
)
from agenttel_server.platform.slo.windows import (
    Counts,
    budget_remaining,
    error_ratio,
    latency_budget_remaining,
    without,
)
from agenttel_server.platform.telemetry_store.base import MAX_BUCKETS_PER_KEY
from agenttel_server.platform.telemetry_store.series import HOUR, MINUTE, ceil_to, floor_to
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
    first; the last is still filling up when ``to`` is now. ``from`` and ``to`` come back as
    what was counted (``counted_range``), and ``covered_from`` says when the store holds
    only part of it.

    Raises ``TelemetryStoreUnavailableError`` when the store can't answer.
    """
    start, end = time_range.start, time_range.end
    step = chart_step(end - start)
    found = (await slo_series(tenant_id, [slo], start, end, step)).get(slo.id)
    now = datetime.now(timezone.utc)
    counted_from, counted_to = counted_range(found, start, end, now)
    return SloSeries(
        slo_id=slo.id,
        from_=counted_from,
        to=counted_to,
        step_seconds=int((found.step if found else step).total_seconds()),
        covered_from=await covered_from(counted_from, now),
        buckets=[_series_bucket(slo, b) for b in found.buckets] if found else [],
    )


class _Running:
    """Counts over any [lo, hi) of a series' buckets, by prefix sums."""

    def __init__(self, buckets: Sequence[SliBucket]) -> None:
        self.buckets = buckets
        self.starts = [b.start for b in buckets]
        self.totals = list(accumulate((b.total for b in buckets), initial=0.0))
        self.errors = list(accumulate((b.errors for b in buckets), initial=0.0))

    def over(self, lo: datetime, hi: datetime) -> Counts:
        i, j = bisect_left(self.starts, lo), bisect_left(self.starts, hi)
        return Counts(total=self.totals[j] - self.totals[i], errors=self.errors[j] - self.errors[i])

    def within(self, lo: datetime, hi: datetime) -> Sequence[SliBucket]:
        return self.buckets[bisect_left(self.starts, lo):bisect_left(self.starts, hi)]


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
    of ``now``. A point is None ("No data") when its window had no requests, or when it
    starts before what the store still holds (``covered_from`` on the result).

    Store reads: one for the past points, two for the point as of now (the SLO window and
    the last hour), and two per correction window. Raises
    ``TelemetryStoreUnavailableError`` when the store can't answer.
    """
    from agenttel_server.platform.storage import storage

    window = timedelta(days=slo.window_days)
    latency = slo.slo_type == SloType.LATENCY
    # A latency point reads whole hours, so its boundaries are whole hours.
    step = max(chart_step(window), HOUR) if latency else chart_step(window)
    read_from = now - window - (step if latency else window)
    series = (await slo_series(tenant_id, [slo], read_from, now, HOUR if latency else step)).get(slo.id)
    corrections = [] if latency else await storage.list_correction_windows(slo.id, ending_after=read_from)
    if not latency and series:
        step = series.step

    held_from = await covered_from(read_from, now)
    running = _Running(series.buckets if series else [])
    if latency:
        points, cut_short = _latency_points(slo, running, now, window, step, held_from)
    else:
        excluded = await _corrected(tenant_id, slo, corrections, read_from, now)
        points, cut_short = _rolling_points(slo, running, excluded, now, window, step, held_from)

    # As of now: the very reads and rule GET /budget's figure comes from, including its
    # coverage. The figure stands over what the store holds, and says from when.
    reading = (await read_slos(tenant_id, [slo], now, set(), corrections=corrections))[slo.id]
    budget = window_budget(slo, reading)
    points.append(BudgetHistoryPoint(at=now, budget_remaining=budget.budget_remaining if budget.has_data else None))
    return SloBudgetHistory(
        slo_id=slo.id,
        window_days=slo.window_days,
        step_seconds=int(step.total_seconds()),
        covered_from=reading.covered_from or (held_from if cut_short else None),
        points=points,
    )


def _rolling_points(
    slo: SloDefinition, running: _Running, excluded: Sequence[_Running], now: datetime,
    window: timedelta, step: timedelta, held_from: datetime | None,
) -> tuple[list[BudgetHistoryPoint], bool]:
    """An availability SLO's past points: the rolling window ending at each boundary, and
    whether the store's coverage cut any of them short."""
    points: list[BudgetHistoryPoint] = []
    cut_short = False
    for start in running.starts:
        at = start + step
        if not now - window < at < now:
            continue
        lo = at - window
        if held_from is not None and lo < held_from:
            cut_short = True
            points.append(BudgetHistoryPoint(at=at, budget_remaining=None))
            continue
        counts = without(running.over(lo, at), [part.over(lo, at) for part in excluded])
        points.append(BudgetHistoryPoint(at=at, budget_remaining=_rounded(budget_remaining(counts, slo.target))))
    return points, cut_short


def _latency_points(
    slo: SloDefinition, running: _Running, now: datetime,
    window: timedelta, step: timedelta, held_from: datetime | None,
) -> tuple[list[BudgetHistoryPoint], bool]:
    """A latency SLO's past points: the worst hour of the step ending at each boundary, then
    one more for the whole hours after the last boundary, which no boundary reads and the
    point as of now (the hour before it) doesn't either. So no hour goes unread."""
    boundaries = [
        at for at in (start + HOUR for start in running.starts)
        if now - window < at < now and at == floor_to(at, step)
    ]
    last_whole_hour = ceil_to(now, HOUR) - HOUR
    spans = [(at - step, at) for at in boundaries]
    if boundaries and boundaries[-1] < last_whole_hour:
        spans.append((boundaries[-1], last_whole_hour))

    points: list[BudgetHistoryPoint] = []
    cut_short = False
    for lo, at in spans:
        if held_from is not None and lo < held_from:
            cut_short = True
            points.append(BudgetHistoryPoint(at=at, budget_remaining=None))
            continue
        burns = (bucket_burn(slo, bucket) for bucket in running.within(lo, at))
        worst = min((latency_budget_remaining(burn) for burn in burns if burn is not None), default=None)
        points.append(BudgetHistoryPoint(at=at, budget_remaining=_rounded(worst)))
    return points, cut_short


def _rounded(remaining: float | None) -> float | None:
    return round(remaining, 4) if remaining is not None else None
