"""SLO Agent budget computation — extracted from SloAgent."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from agenttel_server.agents.memory import AgentMemory
from agenttel_server.core.benchmarks import BURN_RATE_ALERT_WINDOWS
from agenttel_server.models.slo import (
    ChildBudgetEntry,
    CompositeBudget,
    CompositeSloDef,
    CorrectionWindow,
    SloBudget,
    SloDefinition,
    SloType,
    StatusHistoryResponse,
    StatusHistorySummary,
    StatusSegment,
)
from agenttel_server.platform.telemetry.server_values import prefer_server


def compute_budget(
    slo: SloDefinition, metrics: dict[str, float],
    burn_history: list[dict] | None = None,
    correction_windows: list[CorrectionWindow] | None = None,
) -> SloBudget:
    """Compute budget_remaining and burn_rate for an SLO."""
    now = datetime.now(timezone.utc)
    window_minutes = slo.window_days * 24 * 60
    elapsed_minutes = (now - slo.created_at).total_seconds() / 60
    elapsed_fraction = (
        min(elapsed_minutes / window_minutes, 1.0) if window_minutes > 0 else 0.0
    )

    if slo.slo_type == SloType.AVAILABILITY:
        error_budget = 1.0 - slo.target  # e.g. 0.001 for 99.9%
        # Server-computed error rate first (M2b), then the SDK-reported one.
        current_error_rate = prefer_server(metrics, "error_rate")
        burn_rate = (
            current_error_rate / error_budget if error_budget > 0 else 0.0
        )
    else:  # LATENCY
        # Server-computed streaming p99 first (issue #58), then the SDK-reported
        # baseline; a computed p99 of 0 counts as absent.
        p99 = prefer_server(metrics, "latency_p99_ms")
        burn_rate = p99 / slo.target if slo.target > 0 else 0.0

    # Use average burn rate over window if history available
    avg_burn_rate = burn_rate  # default to current
    if burn_history:
        now = datetime.now(timezone.utc)
        window_cutoff = now - timedelta(days=slo.window_days)
        window_rates = []
        for r in burn_history:
            try:
                ts = datetime.fromisoformat(str(r.get("timestamp", "")))
                if ts >= window_cutoff:
                    window_rates.append(float(r.get("burn_rate", 0)))
            except (ValueError, TypeError):
                continue
        if window_rates:
            avg_burn_rate = sum(window_rates) / len(window_rates)

    if slo.slo_type == SloType.AVAILABILITY:
        budget_consumed = avg_burn_rate * elapsed_fraction
        budget_remaining = max(0.0, min(1.0, 1.0 - budget_consumed))
    else:
        budget_remaining = 1.0 if burn_rate <= 1.0 else max(0.0, 1.0 - (burn_rate - 1.0))

    # Minutes remaining only meaningful for availability SLOs
    if slo.slo_type == SloType.AVAILABILITY:
        error_budget = 1.0 - slo.target
        budget_minutes_remaining = budget_remaining * error_budget * window_minutes
    else:
        budget_minutes_remaining = 0.0

    return SloBudget(
        slo_id=slo.id,
        budget_remaining=round(budget_remaining, 4),
        burn_rate=round(burn_rate, 4),
        budget_minutes_remaining=round(budget_minutes_remaining, 2),
    )


def evaluate_multi_window_alerts(
    memory: AgentMemory,
    slo_id: str,
    current_burn_rate: float,
) -> list[dict]:
    """Evaluate burn rate against multi-window alert thresholds.

    Returns a list of triggered alerts ordered by severity (critical first).
    """
    history = memory.get(f"burn_history_{slo_id}", [])
    if not isinstance(history, list):
        history = []

    # Seed with current data point if history is empty
    if not history:
        history = [{
            "burn_rate": current_burn_rate,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }]

    now = datetime.now(timezone.utc)
    triggered: list[dict] = []

    for window in BURN_RATE_ALERT_WINDOWS:
        threshold = float(window["burn_rate"])
        long_window_hours = float(window["long_window_hours"])
        short_window_minutes = float(window["short_window_minutes"])

        # Filter readings within the long window
        long_cutoff = now - timedelta(hours=long_window_hours)
        long_readings = []
        for r in history:
            try:
                ts = datetime.fromisoformat(str(r.get("timestamp", "")))
                if ts >= long_cutoff:
                    long_readings.append(float(r.get("burn_rate", 0)))
            except (ValueError, TypeError):
                continue

        # Filter readings within the short window
        short_cutoff = now - timedelta(minutes=short_window_minutes)
        short_readings = []
        for r in history:
            try:
                ts = datetime.fromisoformat(str(r.get("timestamp", "")))
                if ts >= short_cutoff:
                    short_readings.append(float(r.get("burn_rate", 0)))
            except (ValueError, TypeError):
                continue

        if not long_readings or not short_readings:
            continue

        long_avg = sum(long_readings) / len(long_readings)
        short_avg = sum(short_readings) / len(short_readings)

        if long_avg >= threshold and short_avg >= threshold:
            # Compute projected exhaustion
            if current_burn_rate > 0:
                projected_exhaustion_hours = (
                    (30 * 24) / current_burn_rate  # 30-day window
                )
            else:
                projected_exhaustion_hours = 0.0

            triggered.append({
                "severity": window["severity"],
                "threshold": threshold,
                "long_window_hours": long_window_hours,
                "short_window_minutes": short_window_minutes,
                "long_avg": long_avg,
                "short_avg": short_avg,
                "projected_exhaustion_hours": round(projected_exhaustion_hours, 1),
            })

    # Already ordered by severity (critical, high, medium) from BURN_RATE_ALERT_WINDOWS
    return triggered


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
# T5: Status history computation
# ---------------------------------------------------------------------------


def compute_status_history(
    slo: SloDefinition,
    sli_data_points: list[dict],
    period_days: int = 30,
) -> StatusHistoryResponse:
    """Compute status history segments for an SLO over a period."""
    now = datetime.now(timezone.utc)
    period_start = now - timedelta(days=period_days)
    period_end = now

    if not sli_data_points:
        segment = StatusSegment(
            start=period_start, end=period_end, status="no_data", avg_sli=None,
        )
        return StatusHistoryResponse(
            slo_id=slo.id,
            period_start=period_start,
            period_end=period_end,
            segments=[segment],
            summary=StatusHistorySummary(
                healthy_pct=0, warning_pct=0, critical_pct=0, no_data_pct=100,
            ),
        )

    segments: list[StatusSegment] = []
    for dp in sli_data_points:
        try:
            ts = datetime.fromisoformat(str(dp.get("timestamp", "")))
        except (ValueError, TypeError):
            continue
        if ts < period_start:
            continue

        sli_value = float(dp.get("sli", dp.get("error_rate", 0)))
        if slo.slo_type == SloType.AVAILABILITY:
            actual = 1.0 - sli_value  # availability = 1 - error_rate
            if actual >= slo.target:
                status = "healthy"
            elif actual >= slo.target * 0.9:
                status = "warning"
            else:
                status = "critical"
        else:
            actual = sli_value
            if actual <= slo.target:
                status = "healthy"
            elif actual <= slo.target * 1.1:
                status = "warning"
            else:
                status = "critical"

        segments.append(StatusSegment(
            start=ts, end=ts + timedelta(hours=1), status=status, avg_sli=round(actual, 4),
        ))

    # Merge consecutive same-status segments
    merged: list[StatusSegment] = []
    for seg in segments:
        if merged and merged[-1].status == seg.status:
            sli_avg = None
            if merged[-1].avg_sli is not None and seg.avg_sli is not None:
                sli_avg = round((merged[-1].avg_sli + seg.avg_sli) / 2, 4)
            merged[-1] = StatusSegment(
                start=merged[-1].start, end=seg.end, status=seg.status, avg_sli=sli_avg,
            )
        else:
            merged.append(seg)

    if not merged:
        merged = [StatusSegment(
            start=period_start, end=period_end, status="no_data", avg_sli=None,
        )]

    # Compute summary percentages
    total_duration = (period_end - period_start).total_seconds()
    status_durations: dict[str, float] = {
        "healthy": 0, "warning": 0, "critical": 0, "no_data": 0,
    }
    for seg in merged:
        dur = (seg.end - seg.start).total_seconds()
        status_durations[seg.status] = status_durations.get(seg.status, 0) + dur

    covered = sum(status_durations.values())
    if covered < total_duration:
        status_durations["no_data"] += total_duration - covered

    total = sum(status_durations.values()) or 1
    summary = StatusHistorySummary(
        healthy_pct=round(status_durations["healthy"] / total * 100, 1),
        warning_pct=round(status_durations["warning"] / total * 100, 1),
        critical_pct=round(status_durations["critical"] / total * 100, 1),
        no_data_pct=round(status_durations["no_data"] / total * 100, 1),
    )

    return StatusHistoryResponse(
        slo_id=slo.id,
        period_start=period_start,
        period_end=period_end,
        segments=merged,
        summary=summary,
    )


# ---------------------------------------------------------------------------
# T6: Target impact forecast
# ---------------------------------------------------------------------------


def forecast_target_impact(
    slo: SloDefinition,
    new_target: float,
    burn_history: list[dict],
) -> dict:
    """Replay historical burn rate against a new target to forecast impact."""
    if slo.slo_type == SloType.AVAILABILITY:
        new_error_budget = 1.0 - new_target
        old_error_budget = 1.0 - slo.target
        allowed_downtime_minutes = new_error_budget * slo.window_days * 24 * 60

        alert_count = 0
        for entry in burn_history:
            raw_burn = float(entry.get("burn_rate", 0))
            # Scale burn rate to new target
            if new_error_budget > 0 and old_error_budget > 0:
                scaled_burn = raw_burn * (old_error_budget / new_error_budget)
            else:
                scaled_burn = raw_burn
            if scaled_burn > 1.0:
                alert_count += 1

        samples = len(burn_history) or 1
        estimated_alerts_per_month = round(alert_count / max(samples / 720, 1), 1)
        current_headroom_pct = round(
            (old_error_budget - new_error_budget) / old_error_budget * 100, 1
        ) if old_error_budget > 0 else 0.0
    else:
        allowed_downtime_minutes = 0.0
        alert_count = sum(1 for e in burn_history if float(e.get("burn_rate", 0)) > 1.0)
        samples = len(burn_history) or 1
        estimated_alerts_per_month = round(alert_count / max(samples / 720, 1), 1)
        current_headroom_pct = round(
            (new_target - slo.target) / slo.target * 100, 1
        ) if slo.target > 0 else 0.0

    return {
        "estimated_alerts_per_month": estimated_alerts_per_month,
        "allowed_downtime_minutes": round(allowed_downtime_minutes, 2),
        "current_headroom_pct": current_headroom_pct,
    }


# ---------------------------------------------------------------------------
# T9: Composite budget calculation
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
