"""SLO Agent budget computation — extracted from SloAgent."""

from __future__ import annotations

from datetime import datetime, timedelta

from app.agents.memory import AgentMemory
from app.core.benchmarks import BURN_RATE_ALERT_WINDOWS
from app.models.slo import SloBudget, SloDefinition, SloType


def compute_budget(
    slo: SloDefinition, metrics: dict[str, float]
) -> SloBudget:
    """Compute budget_remaining and burn_rate for an SLO."""
    now = datetime.utcnow()
    window_minutes = slo.window_days * 24 * 60
    elapsed_minutes = (now - slo.created_at).total_seconds() / 60
    elapsed_fraction = (
        min(elapsed_minutes / window_minutes, 1.0) if window_minutes > 0 else 0.0
    )

    if slo.slo_type == SloType.AVAILABILITY:
        error_budget = 1.0 - slo.target  # e.g. 0.001 for 99.9%
        current_error_rate = metrics.get("error_rate", 0.0)
        burn_rate = (
            current_error_rate / error_budget if error_budget > 0 else 0.0
        )
    else:  # LATENCY
        p99 = metrics.get("latency_p99_ms", 0.0)
        burn_rate = p99 / slo.target if slo.target > 0 else 0.0

    if slo.slo_type == SloType.AVAILABILITY:
        budget_consumed = burn_rate * elapsed_fraction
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
    if not isinstance(history, list) or not history:
        return []

    now = datetime.utcnow()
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
