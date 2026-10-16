"""Error Budget Agent learning — tracks budget events and forecast accuracy."""

from __future__ import annotations

from datetime import datetime, timezone

from agenttel_server.agents.memory import AgentMemory

# ---------------------------------------------------------------------------
# Budget event tracking
# ---------------------------------------------------------------------------


async def track_budget_event(
    memory: AgentMemory,
    service: str,
    event_type: str,
    details: dict,
) -> None:
    """Record a budget lifecycle event.

    Args:
        memory: The agent's persistent memory.
        service: The service this event relates to.
        event_type: One of "breach", "zone_change", "freeze_triggered",
            "freeze_lifted", "recovery".
        details: Dict with event-specific metadata (e.g. budget_remaining,
            from_zone, to_zone, burn_rate, etc).
    """
    events_store = memory.get("budget_events", [])
    if not isinstance(events_store, list):
        events_store = []

    entry = {
        "service": service,
        "event_type": event_type,
        "budget_remaining": details.get("budget_remaining"),
        "burn_rate": details.get("burn_rate"),
        "from_zone": details.get("from_zone", ""),
        "to_zone": details.get("to_zone", ""),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }

    events_store.append(entry)
    # Keep last 300 entries
    if len(events_store) > 300:
        events_store = events_store[-300:]

    await memory.set("budget_events", events_store)


def get_breach_patterns(memory: AgentMemory) -> dict:
    """Analyze breach history for patterns.

    Returns which services breach most, common preceding events (zone changes
    before breaches), and mean time between breaches per service.
    """
    events = memory.get("budget_events", [])
    if not isinstance(events, list) or not events:
        return {
            "total_breaches": 0,
            "services_by_breach_count": [],
            "preceding_patterns": {},
            "mean_time_between_breaches": {},
            "recommendation": "No budget event data available yet.",
        }

    # Count breaches per service
    breach_counts: dict[str, int] = {}
    breach_timestamps: dict[str, list[datetime]] = {}

    for ev in events:
        if ev.get("event_type") == "breach":
            svc = ev.get("service", "unknown")
            breach_counts[svc] = breach_counts.get(svc, 0) + 1

            ts = _parse_timestamp(ev.get("timestamp", ""))
            if ts is not None:
                if svc not in breach_timestamps:
                    breach_timestamps[svc] = []
                breach_timestamps[svc].append(ts)

    total_breaches = sum(breach_counts.values())

    # Services sorted by breach count
    sorted_services = sorted(
        breach_counts.items(), key=lambda x: x[1], reverse=True
    )
    services_by_breach_count = [
        {"service": svc, "breaches": count}
        for svc, count in sorted_services
    ]

    # Preceding patterns: what events happen before breaches?
    # Look for zone_change or freeze_triggered events before each breach
    preceding_patterns: dict[str, int] = {}
    for i, ev in enumerate(events):
        if ev.get("event_type") == "breach":
            svc = ev.get("service", "unknown")
            # Look at the 5 events before this one for the same service
            for j in range(max(0, i - 5), i):
                prev = events[j]
                if prev.get("service") == svc:
                    prev_type = prev.get("event_type", "unknown")
                    preceding_patterns[prev_type] = (
                        preceding_patterns.get(prev_type, 0) + 1
                    )

    # Mean time between breaches per service (in hours)
    mtbb: dict[str, float] = {}
    for svc, timestamps in breach_timestamps.items():
        if len(timestamps) >= 2:
            sorted_ts = sorted(timestamps)
            deltas = []
            for k in range(1, len(sorted_ts)):
                delta_hours = (sorted_ts[k] - sorted_ts[k - 1]).total_seconds() / 3600
                deltas.append(delta_hours)
            if deltas:
                mtbb[svc] = round(sum(deltas) / len(deltas), 1)

    # Recommendation
    if total_breaches == 0:
        recommendation = "No breaches recorded. Error budgets are healthy."
    elif total_breaches >= 5 and services_by_breach_count:
        worst = services_by_breach_count[0]
        recommendation = (
            f"{total_breaches} total breaches. '{worst['service']}' has the "
            f"most with {worst['breaches']}. Consider tightening deployment "
            f"gates or increasing error budget headroom for repeat offenders."
        )
    else:
        recommendation = (
            f"{total_breaches} breaches recorded. Continue monitoring "
            f"for recurring patterns."
        )

    return {
        "total_breaches": total_breaches,
        "services_by_breach_count": services_by_breach_count,
        "preceding_patterns": preceding_patterns,
        "mean_time_between_breaches": mtbb,
        "recommendation": recommendation,
    }


# ---------------------------------------------------------------------------
# Forecast accuracy tracking
# ---------------------------------------------------------------------------


async def track_forecast_accuracy(
    memory: AgentMemory,
    service: str,
    predicted_days: float,
    actual_days: float,
) -> None:
    """Record a forecast vs actual exhaustion timing comparison.

    Args:
        memory: The agent's persistent memory.
        service: The service whose budget was forecast.
        predicted_days: The number of days the forecast predicted until exhaustion.
        actual_days: The actual number of days until exhaustion occurred.
    """
    forecasts_store = memory.get("forecast_accuracy", [])
    if not isinstance(forecasts_store, list):
        forecasts_store = []

    error = predicted_days - actual_days  # positive = optimistic (overestimated)

    entry = {
        "service": service,
        "predicted_days": predicted_days,
        "actual_days": actual_days,
        "error": round(error, 2),
        "abs_error": round(abs(error), 2),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }

    forecasts_store.append(entry)
    # Keep last 300 entries
    if len(forecasts_store) > 300:
        forecasts_store = forecasts_store[-300:]

    await memory.set("forecast_accuracy", forecasts_store)


def get_forecast_accuracy_stats(memory: AgentMemory) -> dict:
    """Analyze forecast accuracy: MAE, bias, accuracy by service.

    Returns mean absolute error, whether forecasts are systematically
    optimistic or pessimistic, per-service accuracy, and recommendations
    for adjusting forecast parameters.
    """
    forecasts = memory.get("forecast_accuracy", [])
    if not isinstance(forecasts, list) or not forecasts:
        return {
            "total_forecasts": 0,
            "mean_absolute_error_days": 0.0,
            "mean_error_days": 0.0,
            "bias": "unknown",
            "accuracy_by_service": {},
            "recommendation": "No forecast accuracy data available yet.",
        }

    total = len(forecasts)
    errors = [f.get("error", 0.0) for f in forecasts]
    abs_errors = [f.get("abs_error", abs(f.get("error", 0.0))) for f in forecasts]

    mae = round(sum(abs_errors) / total, 2)
    mean_error = round(sum(errors) / total, 2)

    # Bias: positive mean_error = optimistic (predicted more days than actual)
    # negative = pessimistic (predicted fewer days than actual)
    if mean_error > 0.5:
        bias = "optimistic"
    elif mean_error < -0.5:
        bias = "pessimistic"
    else:
        bias = "neutral"

    # Per-service accuracy
    service_stats: dict[str, dict[str, list[float]]] = {}
    for f in forecasts:
        svc = f.get("service", "unknown")
        if svc not in service_stats:
            service_stats[svc] = {"errors": [], "abs_errors": []}
        service_stats[svc]["errors"].append(f.get("error", 0.0))
        service_stats[svc]["abs_errors"].append(
            f.get("abs_error", abs(f.get("error", 0.0)))
        )

    accuracy_by_service: dict[str, dict] = {}
    for svc, stats in service_stats.items():
        svc_total = len(stats["errors"])
        svc_mae = round(sum(stats["abs_errors"]) / svc_total, 2)
        svc_mean_error = round(sum(stats["errors"]) / svc_total, 2)
        accuracy_by_service[svc] = {
            "count": svc_total,
            "mae_days": svc_mae,
            "mean_error_days": svc_mean_error,
        }

    # Recommendation
    if mae > 5.0:
        recommendation = (
            f"Forecast MAE is {mae} days — accuracy is poor. "
            "Consider using shorter forecast windows or incorporating "
            "deployment frequency data."
        )
    elif bias == "optimistic":
        recommendation = (
            f"Forecasts are systematically optimistic (mean error: +{mean_error} days). "
            "Apply a conservative correction factor to reduce over-prediction."
        )
    elif bias == "pessimistic":
        recommendation = (
            f"Forecasts are systematically pessimistic (mean error: {mean_error} days). "
            "Forecasts may trigger unnecessary early warnings. "
            "Adjust to reduce under-prediction."
        )
    elif mae <= 1.0:
        recommendation = (
            f"Forecast accuracy is excellent (MAE: {mae} days). "
            "Current parameters are well-calibrated."
        )
    else:
        recommendation = (
            f"Forecast accuracy is acceptable (MAE: {mae} days). "
            "Continue monitoring for drift."
        )

    return {
        "total_forecasts": total,
        "mean_absolute_error_days": mae,
        "mean_error_days": mean_error,
        "bias": bias,
        "accuracy_by_service": accuracy_by_service,
        "recommendation": recommendation,
    }


# ---------------------------------------------------------------------------
# Learning summary
# ---------------------------------------------------------------------------


def get_learning_summary(memory: AgentMemory) -> dict:
    """Combine breach patterns and forecast accuracy for the learn() phase.

    Returns a single summary dict with both sub-analyses and a combined
    set of recommendations.
    """
    breach = get_breach_patterns(memory)
    forecast = get_forecast_accuracy_stats(memory)

    recommendations: list[str] = []
    if breach["total_breaches"] > 0:
        recommendations.append(breach["recommendation"])
    if forecast["total_forecasts"] > 0:
        recommendations.append(forecast["recommendation"])

    if not recommendations:
        recommendations.append("No learning data available yet. Continue monitoring.")

    return {
        "breach_patterns": breach,
        "forecast_accuracy": forecast,
        "recommendations": recommendations,
    }


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _parse_timestamp(ts: str) -> datetime | None:
    """Parse ISO-format timestamp to datetime."""
    if not ts:
        return None
    try:
        cleaned = str(ts).replace("Z", "+00:00")
        return datetime.fromisoformat(cleaned)
    except (ValueError, TypeError):
        return None


def summarize_error_budget_learning(memory: AgentMemory) -> str:
    """Summarize Error Budget Agent learning for injection into reason() LLM prompt.

    Pulls breach patterns and forecast accuracy from the error budget
    learning module.
    """
    try:
        summary = get_learning_summary(memory)
    except Exception:
        return ""

    breach_patterns = summary.get("breach_patterns", {})
    forecast_accuracy = summary.get("forecast_accuracy", {})

    total_breaches = int(breach_patterns.get("total_breaches", 0))
    total_forecasts = int(forecast_accuracy.get("total_forecasts", 0))

    if total_breaches == 0 and total_forecasts == 0:
        return ""

    parts: list[str] = []
    if total_breaches > 0:
        recommendation = str(breach_patterns.get("recommendation", ""))
        parts.append(
            f"Budget breach history: {total_breaches} breaches. "
            f"{recommendation}"
        )

    if total_forecasts > 0:
        mae = float(forecast_accuracy.get("mean_absolute_error_days", 0))
        bias = str(forecast_accuracy.get("bias", "unknown"))
        parts.append(
            f"Forecast accuracy: MAE {mae:.1f} days, bias is {bias}."
        )

    return " ".join(parts)
