"""Budget forecasting — pure-Python linear forecasting and trend detection
for error budget exhaustion, burn rate trends, and recovery scenarios."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone

from agenttel_server.platform.slo.windows import even_window, format_burn


def forecast_exhaustion(
    budget_remaining: float,
    burn_rate: float | None,
    window_days: int = 30,
    *,
    sustained: bool = True,
    slo_name: str | None = None,
    runs_out: Callable[[float], float | None] | None = None,
    served_none: bool = False,
) -> dict[str, object]:
    """When an error budget will be exhausted, at a ``burn_rate`` that stays constant.

    ``runs_out`` says how many hours that takes at a burn, from the SLO's own hours walked forward
    (windows.WindowWalk), and an SLO's real forecast is its saved ``exhaustion_hours``. Without one,
    for a rate only being supposed, the window's bad requests are taken as evenly spread. The window
    rolls, so a steady burn of 1 or under settles at 1 − burn left and never runs out.

    A spent budget reads the same at any burn. ``sustained`` False says no burn row is
    firing, so nothing has held long enough, on enough bad requests, to project: an hour
    just over 1 on a nearly empty budget isn't "in 1.9 days". True is for a rate that has
    held, or one being supposed (what-if). Only a sustained rate can be critical.

    Args:
        budget_remaining: Fraction of budget remaining (0.0 - 1.0).
        burn_rate: Current burn rate multiplier (1.0 = nominal); None without
            requests in the last hour, which leaves nothing to project.
        window_days: Total SLO window in days.
        sustained: Whether a burn row is firing at this rate (above).
        slo_name: The SLO this is about, named in the summary.
        runs_out: Hours left at a burn, None if it doesn't get there.
        served_none: With no burn rate, the SLO served nothing in the last hour while spans its
            rule leaves out went on (SloBudget.served_none_last_hour, #353), so it says "served".

    Returns:
        A dict with ``days_until_exhaustion``, ``hours_until_exhaustion``,
        ``exhaustion_date`` (ISO-8601), ``is_critical`` (< 2 days), and
        a human-readable ``summary`` string.
    """
    named = f"{slo_name}: " if slo_name else ""
    if budget_remaining <= 0:
        return {
            "days_until_exhaustion": 0.0,
            "hours_until_exhaustion": 0.0,
            "exhaustion_date": datetime.now(timezone.utc).isoformat(),
            "is_critical": True,
            "summary": f"{named}Budget is already spent",
        }
    if not sustained and burn_rate is not None and burn_rate > 1.0:
        return {
            "days_until_exhaustion": float("inf"),
            "hours_until_exhaustion": float("inf"),
            "exhaustion_date": None,
            "is_critical": False,
            "summary": f"{named}Burning at {format_burn(burn_rate)}, but no alert is firing, so no run-out is forecast",
        }
    if burn_rate is None:
        return {
            "days_until_exhaustion": float("inf"),
            "hours_until_exhaustion": float("inf"),
            "exhaustion_date": None,
            "is_critical": False,
            "summary": f"{named}No requests{' served' if served_none else ''} in the last hour, so there is no rate to project",
        }

    hours_left = (runs_out or (lambda burn: even_window(budget_remaining, window_days).hours_left(burn, 1.0)))(burn_rate)
    if hours_left is None:
        return {
            "days_until_exhaustion": float("inf"),
            "hours_until_exhaustion": float("inf"),
            "exhaustion_date": None,
            "is_critical": False,
            "summary": f"{named}At this rate the budget doesn't run out",
        }

    days_left = hours_left / 24.0
    exhaustion_date = (datetime.now(timezone.utc) + timedelta(days=days_left)).isoformat()
    is_critical = days_left < 2.0
    if days_left < 1.0:
        summary = f"{named}Runs out in {hours_left:.1f} hours at the current burn"
    else:
        summary = f"{named}Runs out in {days_left:.1f} days at the current burn"

    return {
        "days_until_exhaustion": round(days_left, 2),
        "hours_until_exhaustion": round(hours_left, 2),
        "exhaustion_date": exhaustion_date,
        "is_critical": is_critical,
        "summary": summary,
    }


def service_forecast(summary: Mapping[str, object]) -> dict[str, object]:
    """The forecast for a service's summary (service_budgets.ServiceBudget's forecast fields): its
    soonest-running-out SLO, on that SLO's own budget, burn and window, and named."""
    return forecast_exhaustion(
        float(summary.get("forecast_remaining", summary.get("min_budget_remaining", 1.0))),  # type: ignore[arg-type]
        summary.get("forecast_burn_rate"),  # type: ignore[arg-type]
        int(summary.get("forecast_window_days", 30)),  # type: ignore[call-overload]
        sustained=bool(summary.get("forecast_firing")),
        slo_name=str(summary["forecast_slo_name"]) if summary.get("forecast_firing") else None,
        runs_out=lambda _: summary.get("forecast_hours"),  # type: ignore[arg-type,return-value]
        served_none=bool(summary.get("forecast_served_none")),
    )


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


def forecast_exhaustion_with_confidence(
    budget_remaining: float,
    burn_rate: float | None,
    window_days: int = 30,
    burn_rate_history: list[dict[str, object]] | None = None,
    *,
    sustained: bool = True,
    slo_name: str | None = None,
    runs_out: Callable[[float], float | None] | None = None,
    supposing: Callable[[float], float | None] | None = None,
    served_none: bool = False,
) -> dict[str, object]:
    """Forecast budget exhaustion with confidence bands based on burn rate variance.

    Wraps ``forecast_exhaustion`` with best/worst case scenarios derived from
    historical burn rate variance.

    Args:
        budget_remaining: Fraction of budget remaining (0.0 - 1.0).
        burn_rate: Current burn rate multiplier; None without requests in the last hour.
        window_days: Total SLO window in days.
        burn_rate_history: List of {burn_rate, timestamp} dicts for variance.
        runs_out: The forecast's hours left at a burn (``forecast_exhaustion``).
        supposing: The same, for the rates of the bands.

    Returns:
        Dict with hours_to_exhaustion, best_case_hours, worst_case_hours,
        confidence level, and detailed forecast.
    """
    base = forecast_exhaustion(
        budget_remaining, burn_rate, window_days, sustained=sustained, slo_name=slo_name, runs_out=runs_out,
        served_none=served_none,
    )
    base_hours = base["hours_until_exhaustion"]

    if burn_rate_history is None:
        burn_rate_history = []

    # Extract historical burn rates
    rates = [float(h.get("burn_rate", 0)) for h in burn_rate_history if h.get("burn_rate") is not None]

    if len(rates) < 5 or not sustained or budget_remaining <= 0:
        confidence = "low"
        best_hours = None
        worst_hours = None
    else:
        # Compute variance from last 30 samples
        sample = rates[-30:]
        n = len(sample)
        mean = sum(sample) / n
        variance = sum((r - mean) ** 2 for r in sample) / n
        std_dev = variance ** 0.5

        # Best case: lower burn rate (mean - std_dev), clamped to 0
        best_rate = max(0, mean - std_dev)
        worst_rate = mean + std_dev

        best_forecast = forecast_exhaustion(budget_remaining, best_rate, window_days, runs_out=supposing)
        worst_forecast = forecast_exhaustion(budget_remaining, worst_rate, window_days, runs_out=supposing)

        best_hours = best_forecast["hours_until_exhaustion"]
        worst_hours = worst_forecast["hours_until_exhaustion"]

        # Confidence based on coefficient of variation
        cv = (std_dev / mean) if mean > 0 else 0
        if cv < 0.2:
            confidence = "high"
        elif cv < 0.5:
            confidence = "medium"
        else:
            confidence = "low"

    def _safe_round(val: object) -> object:
        if val is None:
            return None
        fval = float(val)
        if math.isinf(fval):
            return None
        return round(fval, 2)

    return {
        "hours_to_exhaustion": _safe_round(base_hours),
        "best_case_hours": _safe_round(best_hours),
        "worst_case_hours": _safe_round(worst_hours),
        "confidence": confidence,
        "burn_rate_current": round(burn_rate, 4) if burn_rate is not None else None,
        "is_critical": base["is_critical"],
        "summary": base["summary"],
        "samples_used": len(rates),
    }


def compute_what_if_scenario(
    current_budget_remaining: float,
    current_burn_rate: float | None,
    assumed_error_rate: float,
    target: float = 0.999,
    window_days: int = 30,
    supposing: Callable[[float], float | None] | None = None,
) -> dict[str, object]:
    """Model a what-if scenario: what happens if the error rate changes?

    Computes the projected burn rate, forecast exhaustion, and zone
    classification under an assumed error rate.

    Args:
        current_budget_remaining: Current budget fraction (0.0 - 1.0).
        current_burn_rate: Current burn rate multiplier; None without requests in the
            last hour (then there is no change to report).
        assumed_error_rate: Hypothetical error rate to model.
        target: SLO target (e.g. 0.999 for 99.9%).
        window_days: SLO window in days.
        supposing: Hours left at a burn (``forecast_exhaustion``).

    Returns:
        Dict with projected_burn_rate, projected_exhaustion, projected_zone,
        burn_rate_delta, and a human-readable summary.
    """
    error_budget = 1.0 - target
    if error_budget <= 0:
        error_budget = 0.001

    projected_burn_rate = assumed_error_rate / error_budget

    forecast = forecast_exhaustion(current_budget_remaining, projected_burn_rate, window_days, runs_out=supposing)

    burn_rate_delta = projected_burn_rate - current_burn_rate if current_burn_rate is not None else None

    # Zone classification based on budget + burn rate
    if current_budget_remaining > 0.5 and projected_burn_rate < 1.0:
        projected_zone = "green"
    elif current_budget_remaining > 0.25 and projected_burn_rate <= 2.0:
        projected_zone = "yellow"
    elif current_budget_remaining > 0.1:
        projected_zone = "orange"
    else:
        projected_zone = "red"

    if projected_burn_rate > 2.0:
        projected_zone = "red" if current_budget_remaining < 0.25 else "orange"

    if burn_rate_delta is None:
        change = "no requests in the last hour to compare with"
    elif burn_rate_delta > 0:
        change = f"increase of {burn_rate_delta:.2f}x"
    elif burn_rate_delta < 0:
        change = f"decrease of {abs(burn_rate_delta):.2f}x"
    else:
        change = "no change of 0.00x"

    summary = (
        f"At {assumed_error_rate:.4%} error rate, burn rate would be "
        f"{projected_burn_rate:.2f}x ({change}). "
        f"{forecast['summary']}"
    )

    return {
        "projected_burn_rate": round(projected_burn_rate, 4),
        "projected_exhaustion_hours": forecast["hours_until_exhaustion"],
        "projected_exhaustion_days": forecast["days_until_exhaustion"],
        "projected_exhaustion_date": forecast["exhaustion_date"],
        "projected_zone": projected_zone,
        "projected_is_critical": forecast["is_critical"],
        "burn_rate_delta": round(burn_rate_delta, 4) if burn_rate_delta is not None else None,
        "summary": summary,
    }


def compute_recovery_scenario(
    current_remaining: float,
    current_burn_rate: float | None,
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
        current_burn_rate: Current burn rate multiplier; None without requests in the
            last hour (no reduction to ask for).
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

    if current_burn_rate is not None and current_burn_rate > 0:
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
