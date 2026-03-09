"""Budget forecasting — pure-Python linear forecasting and trend detection
for error budget exhaustion, burn rate trends, and recovery scenarios."""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone


def forecast_exhaustion(
    budget_remaining: float,
    burn_rate: float,
    window_days: int = 30,
) -> dict[str, object]:
    """Simple linear forecast of when an error budget will be fully exhausted.

    The model assumes the current ``burn_rate`` stays constant.  A burn rate
    of 1.0 means the budget is consumed exactly at the rate that would
    exhaust it by the end of the SLO window.  A burn rate of 2.0 means it
    will be consumed in half the remaining window.

    Args:
        budget_remaining: Fraction of budget remaining (0.0 - 1.0).
        burn_rate: Current burn rate multiplier (1.0 = nominal).
        window_days: Total SLO window in days.

    Returns:
        A dict with ``days_until_exhaustion``, ``hours_until_exhaustion``,
        ``exhaustion_date`` (ISO-8601), ``is_critical`` (< 2 days), and
        a human-readable ``summary`` string.
    """
    if burn_rate <= 0 or budget_remaining >= 1.0:
        return {
            "days_until_exhaustion": float("inf"),
            "hours_until_exhaustion": float("inf"),
            "exhaustion_date": None,
            "is_critical": False,
            "summary": "Budget is not being consumed at the current rate",
        }

    if budget_remaining <= 0:
        now = datetime.now(timezone.utc)
        return {
            "days_until_exhaustion": 0.0,
            "hours_until_exhaustion": 0.0,
            "exhaustion_date": now.isoformat(),
            "is_critical": True,
            "summary": "Budget is already exhausted",
        }

    # At burn_rate == 1.0, the full budget (1.0) would be consumed in
    # exactly window_days.  The amount consumed per day is
    # burn_rate / window_days, so the remaining budget lasts:
    consumed_per_day = burn_rate / window_days if window_days > 0 else burn_rate
    days_left = budget_remaining / consumed_per_day if consumed_per_day > 0 else float("inf")
    hours_left = days_left * 24.0

    now = datetime.now(timezone.utc)
    if math.isinf(days_left):
        exhaustion_date = None
        is_critical = False
        summary = "Budget is not being consumed at the current rate"
    else:
        exhaustion_date = (now + timedelta(days=days_left)).isoformat()
        is_critical = days_left < 2.0
        if days_left < 1.0:
            summary = f"{hours_left:.1f} hours at current burn rate"
        else:
            summary = f"{days_left:.1f} days at current burn rate"

    return {
        "days_until_exhaustion": round(days_left, 2),
        "hours_until_exhaustion": round(hours_left, 2),
        "exhaustion_date": exhaustion_date,
        "is_critical": is_critical,
        "summary": summary,
    }


def detect_burn_trend(
    burn_rate_history: list[dict[str, object]],
    window_hours: int = 24,
) -> dict[str, object]:
    """Analyze burn rate trend over recent history to detect acceleration.

    Each entry in ``burn_rate_history`` should contain::

        {"burn_rate": float, "timestamp": str}   # timestamp is ISO-8601

    The function looks back 1 h, 6 h, and 24 h to determine whether the
    burn rate is accelerating, decelerating, or stable.

    Args:
        burn_rate_history: Chronologically ordered list of burn rate samples.
        window_hours: Maximum lookback window in hours (default 24).

    Returns:
        A dict with ``trend`` ("accelerating" / "stable" / "decelerating"),
        ``current_rate``, historical rates at 1 h/6 h/24 h ago, and
        percentage-change metrics.
    """
    if not burn_rate_history:
        return {
            "trend": "stable",
            "current_rate": 0.0,
            "rate_1h_ago": 0.0,
            "rate_6h_ago": 0.0,
            "rate_24h_ago": 0.0,
            "change_pct_1h": 0.0,
            "change_pct_6h": 0.0,
        }

    now = datetime.now(timezone.utc)

    def _parse_ts(entry: dict[str, object]) -> datetime:
        ts_raw = entry.get("timestamp", "")
        if isinstance(ts_raw, datetime):
            return ts_raw
        try:
            return datetime.fromisoformat(str(ts_raw))
        except (ValueError, TypeError):
            return datetime.min.replace(tzinfo=timezone.utc)

    # Sort ascending by timestamp (defensive — caller should already sort)
    sorted_history = sorted(burn_rate_history, key=_parse_ts)

    current_rate = float(sorted_history[-1].get("burn_rate", 0.0))

    def _rate_at_offset(hours: int) -> float:
        """Find the burn rate closest to ``hours`` ago."""
        target = now - timedelta(hours=hours)
        best: dict[str, object] | None = None
        best_delta = timedelta(days=9999)
        for entry in sorted_history:
            ts = _parse_ts(entry)
            delta = abs(ts - target)
            if delta < best_delta:
                best_delta = delta
                best = entry
        if best is None:
            return current_rate
        return float(best.get("burn_rate", 0.0))

    rate_1h = _rate_at_offset(1)
    rate_6h = _rate_at_offset(6)
    rate_24h = _rate_at_offset(min(24, window_hours))

    def _pct_change(old: float, new: float) -> float:
        if old == 0:
            return 0.0 if new == 0 else 100.0
        return round(((new - old) / abs(old)) * 100.0, 2)

    change_1h = _pct_change(rate_1h, current_rate)
    change_6h = _pct_change(rate_6h, current_rate)

    # Classify trend: if the 1h change is positive and > 10%, accelerating
    # If negative and < -10%, decelerating.  Otherwise stable.
    accel_threshold = 10.0
    if change_1h > accel_threshold:
        trend = "accelerating"
    elif change_1h < -accel_threshold:
        trend = "decelerating"
    else:
        trend = "stable"

    return {
        "trend": trend,
        "current_rate": round(current_rate, 4),
        "rate_1h_ago": round(rate_1h, 4),
        "rate_6h_ago": round(rate_6h, 4),
        "rate_24h_ago": round(rate_24h, 4),
        "change_pct_1h": change_1h,
        "change_pct_6h": change_6h,
    }


def compute_recovery_scenario(
    current_remaining: float,
    current_burn_rate: float,
    target_remaining: float,
    window_days: int = 30,
) -> dict[str, object]:
    """Compute what is needed to recover the budget to a target level.

    This answers the question: *"If we reduce burn rate to X, how long until
    we are back at target_remaining?"*

    The SLO window naturally replenishes budget: at burn_rate == 0 the
    budget recovers to 1.0 over the remaining window.  We compute the
    maximum burn rate allowed to still reach ``target_remaining`` by the
    end of the window and the number of zero-burn days needed to naturally
    recover.

    Args:
        current_remaining: Current budget fraction (0.0 - 1.0).
        current_burn_rate: Current burn rate multiplier.
        target_remaining: Desired budget fraction to recover to.
        window_days: SLO window length in days.

    Returns:
        A dict with ``required_burn_rate``, ``burn_rate_reduction_pct``,
        ``recovery_days``, ``is_achievable``, and ``summary``.
    """
    if current_remaining >= target_remaining:
        return {
            "required_burn_rate": current_burn_rate,
            "burn_rate_reduction_pct": 0.0,
            "recovery_days": 0.0,
            "is_achievable": True,
            "summary": "Budget is already at or above the target level",
        }

    deficit = target_remaining - current_remaining

    # Recovery at zero burn: budget replenishes at 1/window_days per day
    replenish_per_day = 1.0 / window_days if window_days > 0 else 0.0
    recovery_days = (
        round(deficit / replenish_per_day, 2) if replenish_per_day > 0
        else float("inf")
    )

    # Maximum burn rate to still reach target by end of window.
    # At burn_rate == X, net consumption per day is (X - 1)/window_days
    # (budget replenishes at 1/window_days, consumed at X/window_days).
    # To *not* lose any more budget: X must be <= 1.0.
    # To *gain* budget: X < 1.0.
    # Required rate so deficit is recovered over remaining window:
    #   deficit = (1 - X) / window_days * window_days = 1 - X
    #   => X = 1 - deficit
    required_rate = max(0.0, 1.0 - deficit)

    if current_burn_rate > 0:
        reduction_pct = round(
            ((current_burn_rate - required_rate) / current_burn_rate) * 100.0, 2
        )
    else:
        reduction_pct = 0.0

    is_achievable = required_rate >= 0.0 and deficit <= 1.0

    if not is_achievable:
        summary = (
            "Recovery to target is not achievable within the current SLO window"
        )
    elif required_rate <= 0:
        summary = (
            f"Requires complete error elimination for ~{recovery_days:.0f} days"
        )
    else:
        summary = (
            f"Reduce burn rate to {required_rate:.2f}x "
            f"({reduction_pct:.0f}% reduction) to recover in ~{recovery_days:.0f} days"
        )

    return {
        "required_burn_rate": round(required_rate, 4),
        "burn_rate_reduction_pct": reduction_pct,
        "recovery_days": recovery_days,
        "is_achievable": is_achievable,
        "summary": summary,
    }
