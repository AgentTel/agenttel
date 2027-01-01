"""An SLO's error budget as it stood at a moment, and the peak hour's burn over a span.

Both are measured by the rules the budget uses now: what's bad from ``definition.sli_counts``, correction
windows removed, every count through the ``reads`` functions and the caller's ``now`` given to each.

    budget_at(tenant, slo, at, now)
        window [at − W, at)
        ├─ whole hours [at − W, floor(at, 1 h)) ──▶ reads.sli_window, from where the store starts it
        └─ that hour's minutes [floor(at, 1 h), at) ─▶ reads.slo_series at 1 min, the minute `at` falls in whole
           (none when `at` is on the hour; no figure when they come back in hours: the store no longer
           keeps them, and a figure to the end of that hour would count what came after `at`)
        each part less what its correction windows cover (those added by ``corrections_as_of``, if given)
        ──▶ measure.window_budget on a reading of the window: GET /budget's one rule for No data

    peak_burn(tenant, slo, start, end, now)
        reads.slo_series over [start − 1 h, end) at the finest of PEAK_STEPS giving ≤ PEAK_MAX_ENDS hour ends
        ──▶ a rolling hour ending at each step boundary in (start, end], by prefix sums (RunningCounts),
            corrections removed; an hour with fewer than MIN_LONG_BAD bad requests is never the peak
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta

from agenttel_server.models.slo import CorrectionWindow, SloDefinition
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.slo.definition import needs_latency
from agenttel_server.platform.slo.measure import window_budget
from agenttel_server.platform.slo.reads import (
    RunningCounts,
    SloReading,
    _covered_from,
    correction_parts,
    counted_start,
    first_requests,
    own_start,
    sli_window,
    slo_key,
    slo_series,
    slo_window,
    without_corrections,
)
from agenttel_server.platform.slo.windows import (
    MIN_LONG_BAD,
    Counts,
    allowed_bad,
    burn_rate,
    without,
)
from agenttel_server.platform.telemetry_store import telemetry_store
from agenttel_server.platform.telemetry_store.series import (
    HOUR,
    MINUTE,
    ceil_to,
    floor_to,
    plan_series,
    present,
    to_utc,
)

# The steps a peak's rolling hours end on, finest first, and the most hour ends a span is read with.
PEAK_STEPS = (MINUTE, 5 * MINUTE, 15 * MINUTE, HOUR)
PEAK_MAX_ENDS = 2000


@dataclass(frozen=True)
class BudgetAt:
    """An SLO's error budget over its window ending at ``at``."""

    slo_id: str
    at: datetime
    has_data: bool
    budget_remaining: float | None  # None whenever has_data is False: never a full budget
    sli: float | None  # None whenever has_data is False
    total: float  # the window's requests, corrections removed; 0.0 with none
    bad: float
    allowed_bad: float
    covered_from: datetime | None  # as SloBudget.covered_from, for the window ending at ``at``
    corrections_removed: int


def _own_tenant(tenant_id: str) -> None:
    """Store reads take ``tenant_id``, corrections come from storage under the request's tenant: the two
    must be one."""
    if tenant_id != get_tenant_id():
        raise ValueError("tenant_id is not the request's tenant")


async def _corrections(slo: SloDefinition, ending_after: datetime, as_of: datetime | None) -> list[CorrectionWindow]:
    """The SLO's correction windows ending after ``ending_after``; with ``as_of``, only those added by then."""
    from agenttel_server.platform.storage import storage

    found = await storage.list_correction_windows(slo.id, ending_after=ending_after)
    return [c for c in found if as_of is None or to_utc(c.created_at) <= as_of]


async def budget_at(
    tenant_id: str, slo: SloDefinition, at: datetime, *,
    now: datetime | None = None, corrections_as_of: datetime | None = None,
) -> BudgetAt | None:
    """An SLO's budget over its window ending at ``at``, as GET /budget measured it then: the window's
    whole hours (``reads.sli_window``), then the minutes of the hour ``at`` falls in (``reads.slo_series``),
    so nothing after the minute ``at`` falls in counts. Each store read is given ``now`` (None: the clock,
    read once). Corrections are those stored now, or only those added by ``corrections_as_of``.

    A window whose start is more than 7 days before ``now`` is read in whole hours from the hour it starts
    in, as a 30-day window is now: a 7-day budget at a past moment can count up to an hour more at its start
    than GET /budget counted then. Its end is exact to the minute.

    The SLO is measured by the definition it's given: to read the budget as it stood, pass the SLO as it was.

    None when the figure can't be read as it stood: a saved row whose window can't be read, or an ``at``
    inside an hour whose minutes the store no longer reads (never a figure to the end of that hour).
    Raises ``ValueError`` before any read for an ``at`` after ``now`` or a ``tenant_id`` that isn't the
    request's. Store errors (``TelemetryStoreUnavailableError``, ``TelemetryQueryLimitError``) reach the
    caller. A window with no requests is No data: ``budget_remaining`` and ``sli`` None, never 1.0.
    """
    now, at = present(now), to_utc(at)
    if corrections_as_of is not None:
        corrections_as_of = to_utc(corrections_as_of)
    _own_tenant(tenant_id)
    if at > now:
        raise ValueError("at is after now")
    window = slo_window(slo)
    if window is None:
        return None
    start, hour_start = at - window, floor_to(at, HOUR)
    key = slo_key(slo)

    minutes = None
    if hour_start < at:
        minutes = (await slo_series(tenant_id, [slo], hour_start, at, MINUTE, now=now, with_p99=False)).get(slo.id)
        read = minutes if minutes is not None else plan_series(hour_start, at, MINUTE, now=now)
        if read.resolution != MINUTE:
            return None

    whole = (await sli_window(
        tenant_id, [key], start, hour_start, now=now, with_latency=needs_latency([slo]), with_p99=False,
    )).get(key)
    corrections = await _corrections(slo, start, corrections_as_of)
    counts, _ = await without_corrections(tenant_id, slo, whole, corrections, start, hour_start, now=now)
    if minutes is not None:
        counted_end = ceil_to(at, MINUTE)
        parts = await correction_parts(tenant_id, slo, corrections, hour_start, at, now=now)
        in_hour = without(
            RunningCounts(slo, minutes.buckets).over(hour_start, counted_end),
            [part.over(hour_start, counted_end) for part in parts],
        )
        counts = Counts(counts.total + in_hour.total, counts.bad + in_hour.bad)

    counted_from = whole.start if whole is not None else start
    first = (await first_requests(tenant_id, [key], at, present=now)).get(key)
    reading = SloReading(
        slo_window=counts,
        current=Counts(0.0, 0.0),
        corrections_removed=sum(1 for c in corrections if max(c.start, counted_from) < min(c.end, at)),
        covered_from=_covered_from(whole, own_start(first, getattr(telemetry_store, "started_at", None)), start),
    )
    budget = window_budget(slo, reading)
    return BudgetAt(
        slo_id=slo.id,
        at=at,
        has_data=budget.has_data,
        budget_remaining=budget.budget_remaining if budget.has_data else None,
        sli=budget.sli if budget.has_data else None,
        total=round(counts.total, 3),
        bad=round(counts.bad, 3),
        allowed_bad=round(allowed_bad(counts.total, slo.objective), 3),
        covered_from=budget.covered_from,
        corrections_removed=reading.corrections_removed,
    )


@dataclass(frozen=True)
class PeakBurn:
    """The highest burn rate over one hour ending in (start, end]."""

    burn_rate: float  # rounded to 4 places, as burn_series gives it
    at: datetime  # that hour's end, the earliest on a tie
    total: float
    bad: float


def _peak_step(start: datetime, end: datetime) -> timedelta:
    """The finest of PEAK_STEPS with at most PEAK_MAX_ENDS hour ends in the span; an hour when none has."""
    return next((step for step in PEAK_STEPS if math.ceil((end - start) / step) <= PEAK_MAX_ENDS), HOUR)


def _hour_ends(start: datetime, end: datetime, step: timedelta) -> list[datetime]:
    """Every step boundary after ``start`` and before ``end``, then ``end`` when it's on one or the step is a
    minute: a coarser bucket holding ``end`` runs past it."""
    ends = []
    boundary = floor_to(start, step) + step
    while boundary < end:
        ends.append(boundary)
        boundary += step
    if step == MINUTE or floor_to(end, step) == end:
        ends.append(end)
    return ends


async def peak_burn(
    tenant_id: str, slo: SloDefinition, start: datetime, end: datetime, *,
    now: datetime | None = None, corrections_as_of: datetime | None = None,
) -> PeakBurn | None:
    """The highest burn rate over any rolling hour ending in (start, end], with its counts: one hour ending
    at each step boundary, the step the finest of PEAK_STEPS giving at most PEAK_MAX_ENDS of them (the store
    may round it up, and its own is used). Corrections are removed as ``budget_at`` removes them.

    An hour with fewer than MIN_LONG_BAD bad requests is never the peak: it couldn't fire a burn row
    (``windows.enough_bad``). A span whose read starts over 7 days before ``now`` comes back in whole hours,
    so its hours are clock hours.

    None when no hour qualifies, or the span holds no requests. Raises ``ValueError`` before any read when
    ``end`` isn't after ``start``, ``end`` is after ``now``, or ``tenant_id`` isn't the request's.
    """
    now, start, end = present(now), to_utc(start), to_utc(end)
    if corrections_as_of is not None:
        corrections_as_of = to_utc(corrections_as_of)
    _own_tenant(tenant_id)
    if end <= start:
        raise ValueError("end is not after start")
    if end > now:
        raise ValueError("end is after now")
    read_from = start - HOUR
    found = (await slo_series(
        tenant_id, [slo], read_from, end, _peak_step(start, end), now=now, with_p99=False,
    )).get(slo.id)
    if found is None or not found.buckets:
        return None
    corrections = await _corrections(slo, read_from, corrections_as_of)
    parts = await correction_parts(tenant_id, slo, corrections, await counted_start(read_from, end, now), end, now=now)
    running = RunningCounts(slo, found.buckets)
    peak: PeakBurn | None = None
    for hi in _hour_ends(start, end, found.step):
        lo = hi - HOUR
        counts = without(running.over(lo, hi), [part.over(lo, hi) for part in parts])
        if counts.bad < MIN_LONG_BAD:
            continue
        rate = burn_rate(counts, slo.objective)
        if rate is None:
            continue
        rate = round(rate, 4)  # as it's given: a later hour equal to it in 4 places isn't higher
        if peak is None or rate > peak.burn_rate:
            peak = PeakBurn(burn_rate=rate, at=hi, total=round(counts.total, 3), bad=round(counts.bad, 3))
    return peak
