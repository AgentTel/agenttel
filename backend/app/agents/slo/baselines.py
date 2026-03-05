"""SLO Agent baseline analysis — extracted from SloAgent."""

from __future__ import annotations

from datetime import datetime, timedelta

from app.agents.memory import AgentMemory


def analyze_baseline_shifts(memory: AgentMemory) -> list[dict]:
    """Analyze baseline trends for all tracked service/operation pairs.

    Compares the most recent 7 days of readings against the previous 7 days
    to detect improvements (tighten) or degradations (loosen).
    """
    shifts: list[dict] = []
    now = datetime.utcnow()
    current_start = now - timedelta(days=7)
    previous_start = now - timedelta(days=14)

    for key in memory.all_keys:
        if not key.startswith("baseline_history_"):
            continue

        suffix = key[len("baseline_history_"):]
        if "||" not in suffix:
            continue
        service, operation = suffix.split("||", 1)

        history = memory.get(key, [])
        if not isinstance(history, list):
            continue

        current_readings: list[dict] = []
        previous_readings: list[dict] = []

        for r in history:
            try:
                ts = datetime.fromisoformat(str(r.get("timestamp", "")))
            except (ValueError, TypeError):
                continue

            if ts >= current_start:
                current_readings.append(r)
            elif ts >= previous_start:
                previous_readings.append(r)

        if len(current_readings) < 5 or len(previous_readings) < 5:
            continue

        # Analyze error_rate and latency_p99_ms
        for metric in ("error_rate", "latency_p99_ms"):
            current_vals = [float(r.get(metric, 0)) for r in current_readings]
            previous_vals = [float(r.get(metric, 0)) for r in previous_readings]

            current_avg = sum(current_vals) / len(current_vals)
            previous_avg = sum(previous_vals) / len(previous_vals)

            if previous_avg == 0:
                continue

            change_pct = round(
                ((current_avg - previous_avg) / previous_avg) * 100, 1
            )

            if change_pct <= -20:
                # >20% improvement -> tighten
                shifts.append({
                    "service": service,
                    "operation": operation,
                    "metric": metric,
                    "direction": "tighten",
                    "previous_avg": round(previous_avg, 6),
                    "current_avg": round(current_avg, 6),
                    "change_pct": change_pct,
                    "reasoning": (
                        f"{metric} improved {abs(change_pct)}% "
                        f"(from {previous_avg:.6f} to {current_avg:.6f}). "
                        f"Consider tightening SLO target."
                    ),
                })
            elif change_pct >= 10:
                # >10% degradation -> loosen / warn
                shifts.append({
                    "service": service,
                    "operation": operation,
                    "metric": metric,
                    "direction": "loosen",
                    "previous_avg": round(previous_avg, 6),
                    "current_avg": round(current_avg, 6),
                    "change_pct": change_pct,
                    "reasoning": (
                        f"{metric} degraded {change_pct}% "
                        f"(from {previous_avg:.6f} to {current_avg:.6f}). "
                        f"Current SLO target may become unachievable."
                    ),
                })

    return shifts
