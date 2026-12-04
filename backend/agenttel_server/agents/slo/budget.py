"""SLO budget forecasting, status history, target impact and composite budgets.

Budgets and burn alerts themselves are measured in ``platform/slo`` (shared
with the Error Budget agent and the SLO API).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from agenttel_server.models.slo import (
    ChildBudgetEntry,
    CompositeBudget,
    CompositeSloDef,
    SloBudget,
    SloDefinition,
    StatusHistoryResponse,
    StatusHistorySummary,
    StatusSegment,
)
from agenttel_server.platform.slo.status import slice_status
from agenttel_server.platform.slo.windows import Counts

# ---------------------------------------------------------------------------
# Budget forecasting
# ---------------------------------------------------------------------------


def forecast_budget_exhaustion(
    burn_rate_history: list[dict],
    current_budget_remaining: float,
    window_days: int = 30,
) -> dict:
    """Forecast when error budget will be exhausted based on burn rate trend.

    Uses recent burn rate history to compute both instantaneous and
    trend-based exhaustion estimates.

    Args:
        burn_rate_history: List of dicts with burn_rate, budget_remaining,
                          and timestamp fields.
        current_budget_remaining: Current budget fraction (0.0 to 1.0).
        window_days: The SLO window period in days.

    Returns:
        Dict with days_until_exhaustion, exhaustion_date, trend,
        confidence, at_current_rate, and at_trend_rate.
    """
    if not burn_rate_history or current_budget_remaining <= 0:
        return {
            "days_until_exhaustion": 0.0,
            "exhaustion_date": datetime.now(timezone.utc).isoformat(),
            "trend": "stable",
            "confidence": 0.0,
            "at_current_rate": 0.0,
            "at_trend_rate": 0.0,
        }

    if current_budget_remaining >= 1.0:
        # Full budget — unlikely to exhaust soon
        return {
            "days_until_exhaustion": float(window_days),
            "exhaustion_date": (
                datetime.now(timezone.utc) + timedelta(days=window_days)
            ).isoformat(),
            "trend": "stable",
            "confidence": 0.3,
            "at_current_rate": float(window_days),
            "at_trend_rate": float(window_days),
        }

    # Get current burn rate (latest reading)
    current_burn_rate = float(burn_rate_history[-1].get("burn_rate", 1.0))

    # At-current-rate: simple linear projection
    if current_burn_rate > 0:
        at_current_rate_days = (
            current_budget_remaining * window_days / current_burn_rate
        )
    else:
        at_current_rate_days = float(window_days)

    # Trend analysis: fit linear trend to burn rates over time
    points: list[tuple[float, float]] = []
    base_time: datetime | None = None

    for r in burn_rate_history:
        try:
            ts = datetime.fromisoformat(str(r.get("timestamp", "")))
            br = float(r.get("burn_rate", 0))
        except (ValueError, TypeError):
            continue

        if base_time is None:
            base_time = ts

        hours = (ts - base_time).total_seconds() / 3600.0
        points.append((hours, br))

    trend = "stable"
    at_trend_rate_days = at_current_rate_days
    confidence = 0.5

    if len(points) >= 5 and base_time is not None:
        # Linear regression on burn rate over time
        n = len(points)
        sum_x = sum(p[0] for p in points)
        sum_y = sum(p[1] for p in points)
        sum_xy = sum(p[0] * p[1] for p in points)
        sum_x2 = sum(p[0] ** 2 for p in points)

        denom = n * sum_x2 - sum_x * sum_x
        if abs(denom) > 1e-10:
            slope = (n * sum_xy - sum_x * sum_y) / denom

            # Determine trend
            avg_burn_rate = sum_y / n if n > 0 else 1.0
            relative_slope = slope / avg_burn_rate if avg_burn_rate > 0 else 0.0

            if relative_slope > 0.01:  # >1% increase per hour
                trend = "accelerating"
            elif relative_slope < -0.01:
                trend = "decelerating"
            else:
                trend = "stable"

            # Project using trend: estimate average burn rate over remaining period
            # Estimate future average burn rate (current + half-period trend)
            remaining_hours = at_current_rate_days * 24
            future_avg_burn = max(
                0.1,
                current_burn_rate + slope * (remaining_hours / 2),
            )

            if future_avg_burn > 0:
                at_trend_rate_days = (
                    current_budget_remaining * window_days / future_avg_burn
                )
            else:
                at_trend_rate_days = float(window_days)

            # Confidence based on data quantity and consistency
            confidence = min(0.95, 0.3 + len(points) * 0.02)
            if trend == "stable":
                confidence = min(0.95, confidence + 0.1)

    # Clamp days to reasonable bounds
    days_until = max(0.0, min(float(window_days * 2), at_trend_rate_days))
    at_current_rate_days = max(0.0, min(float(window_days * 2), at_current_rate_days))
    at_trend_rate_days = max(0.0, min(float(window_days * 2), at_trend_rate_days))

    exhaustion_date = (
        datetime.now(timezone.utc) + timedelta(days=days_until)
    ).isoformat()

    return {
        "days_until_exhaustion": round(days_until, 2),
        "exhaustion_date": exhaustion_date,
        "trend": trend,
        "confidence": round(confidence, 2),
        "at_current_rate": round(at_current_rate_days, 2),
        "at_trend_rate": round(at_trend_rate_days, 2),
    }


def compute_recovery_scenario(
    current_budget_remaining: float,
    current_burn_rate: float,
    target_budget_remaining: float,
    window_days: int = 30,
) -> dict:
    """Compute what burn rate is needed to recover to a target budget level.

    Given the current budget state and a desired target budget remaining at
    end of window, calculates the required burn rate and whether recovery
    is achievable.

    Args:
        current_budget_remaining: Current budget fraction (0.0 to 1.0).
        current_burn_rate: Current burn rate (1.0 = nominal).
        target_budget_remaining: Desired budget remaining at end of window.
        window_days: SLO window period in days.

    Returns:
        Dict with required_burn_rate, reduction_needed_pct,
        recovery_days, and is_achievable.
    """
    if current_budget_remaining <= 0:
        return {
            "required_burn_rate": 0.0,
            "reduction_needed_pct": 100.0,
            "recovery_days": float(window_days),
            "is_achievable": False,
        }

    if current_budget_remaining >= target_budget_remaining:
        # Already at or above target
        return {
            "required_burn_rate": current_burn_rate,
            "reduction_needed_pct": 0.0,
            "recovery_days": 0.0,
            "is_achievable": True,
        }

    # Budget deficit to recover
    deficit = target_budget_remaining - current_budget_remaining

    # To recover deficit over remaining window, we need to under-burn.
    # At burn_rate=0, budget replenishes as the window slides forward.
    # Required burn rate is the rate that would leave target_budget at end of window.
    #
    # Budget consumed at rate r over window_days: r * 1.0 (full window)
    # We need: 1.0 - r_required = target_budget_remaining
    # So: r_required = 1.0 - target_budget_remaining
    required_burn_rate = max(0.0, 1.0 - target_budget_remaining)

    # How much do we need to reduce?
    if current_burn_rate > 0:
        reduction_pct = round(
            max(0.0, (1.0 - required_burn_rate / current_burn_rate) * 100),
            1,
        )
    else:
        reduction_pct = 0.0

    # How long until we'd recover at the required rate?
    if current_burn_rate > required_burn_rate and current_burn_rate > 0:
        rate_diff = current_burn_rate - required_burn_rate
        recovery_days = round(
            deficit / (rate_diff / window_days) if rate_diff > 0 else float(window_days),
            1,
        )
    else:
        recovery_days = 0.0

    # Is it achievable? We can't go below 0 burn rate.
    # A required burn rate < 0.3 means we need near-zero errors — very hard.
    is_achievable = required_burn_rate >= 0 and reduction_pct < 90

    return {
        "required_burn_rate": round(required_burn_rate, 4),
        "reduction_needed_pct": reduction_pct,
        "recovery_days": min(recovery_days, float(window_days)),
        "is_achievable": is_achievable,
    }


# ---------------------------------------------------------------------------
# Status history computation
# ---------------------------------------------------------------------------


def compute_status_history(
    slo: SloDefinition,
    sli_data_points: list[dict],
    period_start: datetime,
    period_end: datetime,
    step: timedelta = timedelta(hours=1),
    covered_from: datetime | None = None,
    *,
    as_of: datetime,
    resolution: timedelta,
) -> StatusHistoryResponse:
    """Status segments for an SLO over [period_start, period_end) from its counts per ``step``.

    A segment is clipped to the range. Time without requests is in no segment and counts
    as no data, so neighbouring segments merge only when nothing lies between them. Time
    before ``covered_from`` is in no segment either and counts apart, as not held: deleted
    history isn't time without requests. A merged segment's SLI is good requests over all
    requests in it, so a busy hour weighs more than a quiet one. ``as_of``, ``step`` and
    ``resolution`` are the plan the counts were read with, which the response says.
    """
    plan = {"as_of": as_of, "step_seconds": int(step.total_seconds()), "resolution_seconds": int(resolution.total_seconds())}
    held_from = min(max(period_start, covered_from), period_end) if covered_from is not None else period_start
    total_duration = (period_end - period_start).total_seconds()
    not_held_pct = round((held_from - period_start).total_seconds() / total_duration * 100, 1) if total_duration else 0.0
    if not sli_data_points:
        segment = StatusSegment(
            start=held_from, end=period_end, status="no_data", avg_sli=None,
        )
        return StatusHistoryResponse(
            slo_id=slo.id,
            period_start=period_start,
            period_end=period_end,
            **plan,
            covered_from=covered_from,
            segments=[segment],
            summary=StatusHistorySummary(healthy_pct=0, no_data_pct=round(100 - not_held_pct, 1), not_held_pct=not_held_pct),
        )

    # A series keeps a part-hour's rounding; a slice's SLI shows to 6 places, so a slice over
    # budget can't round to 100%.
    digits = 6
    segments: list[StatusSegment] = []
    counts: list[Counts] = []
    for dp in sli_data_points:
        try:
            ts = datetime.fromisoformat(str(dp.get("timestamp", "")))
        except (ValueError, TypeError):
            continue
        start, end = max(ts, held_from), min(ts + step, period_end)
        if end <= start:
            continue

        slice_counts = Counts(total=float(dp["total"]), bad=float(dp["bad"]))  # type: ignore[arg-type]
        # The shared slice rule (platform/slo/status.py).
        status = slice_status(slice_counts, slo.objective)
        segments.append(StatusSegment(
            start=start, end=end, status=status, avg_sli=round(1.0 - slice_counts.bad / slice_counts.total, digits),
        ))
        counts.append(slice_counts)

    # Merge touching same-status segments; a merged segment's SLI comes from the summed counts.
    merged: list[StatusSegment] = []
    summed: list[Counts] = []
    for seg, part in zip(segments, counts, strict=True):
        if merged and merged[-1].status == seg.status and merged[-1].end == seg.start:
            whole = Counts(summed[-1].total + part.total, summed[-1].bad + part.bad)
            summed[-1] = whole
            merged[-1] = StatusSegment(
                start=merged[-1].start, end=seg.end, status=seg.status, avg_sli=round(1.0 - whole.bad / whole.total, digits),
            )
        else:
            merged.append(seg)
            summed.append(part)

    if not merged:
        merged = [StatusSegment(
            start=held_from, end=period_end, status="no_data", avg_sli=None,
        )]

    # Compute summary percentages
    status_durations: dict[str, float] = {
        "healthy": 0, "at_risk": 0, "breached": 0, "no_data": 0,
    }
    for seg in merged:
        dur = (seg.end - seg.start).total_seconds()
        status_durations[seg.status] = status_durations.get(seg.status, 0) + dur

    held_duration = (period_end - held_from).total_seconds()
    covered = sum(status_durations.values())
    if covered < held_duration:
        status_durations["no_data"] += held_duration - covered

    total = total_duration or 1
    pct = {status: round(duration / total * 100, 1) for status, duration in status_durations.items()}
    summary = StatusHistorySummary(
        healthy_pct=pct["healthy"], at_risk_pct=pct["at_risk"], breached_pct=pct["breached"],
        no_data_pct=pct["no_data"], not_held_pct=not_held_pct,
        warning_pct=pct["at_risk"], critical_pct=pct["breached"],
    )

    return StatusHistoryResponse(
        slo_id=slo.id,
        period_start=period_start,
        period_end=period_end,
        **plan,
        covered_from=covered_from,
        segments=merged,
        summary=summary,
    )


# ---------------------------------------------------------------------------
# Composite budget calculation
# ---------------------------------------------------------------------------


def compute_composite_budget(
    composite: CompositeSloDef,
    child_budgets: dict[str, SloBudget],
) -> CompositeBudget:
    """Compute weighted composite budget from child SLO budgets."""
    entries: list[ChildBudgetEntry] = []
    weighted_sum = 0.0
    worst = 1.0

    for child in composite.child_slis:
        budget = child_budgets.get(child.slo_id)
        if budget is None:
            continue
        entries.append(ChildBudgetEntry(
            slo_id=child.slo_id,
            weight=child.weight,
            budget_remaining=budget.budget_remaining,
            burn_rate=budget.burn_rate,
        ))
        weighted_sum += child.weight * budget.budget_remaining
        worst = min(worst, budget.budget_remaining)

    return CompositeBudget(
        composite_slo_id=composite.id,
        weighted_budget_remaining=round(weighted_sum, 4),
        worst_child_budget=round(worst, 4),
        child_budgets=entries,
    )
