"""SLO Agent baseline analysis — extracted from SloAgent."""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone

from agenttel_server.agents.slo.formatting import format_ms, format_pct

# A baseline shift compares the last this many days of hourly readings with as many days before them.
SHIFT_DAYS = 7


def compute_percentile_baselines(history: list[dict]) -> dict:
    """Compute P50/P90/P95/P99 baselines from metric history.

    Args:
        history: List of reading dicts with keys like error_rate,
                 latency_p99_ms, throughput_rpm, and timestamp.

    Returns:
        Dict keyed by metric name, each containing p50, p90, p95, p99 values.
        Example: {"error_rate": {"p50": 0.001, "p90": 0.003, ...}, ...}
    """
    if not history:
        return {}

    metrics = ("error_rate", "latency_p99_ms", "throughput_rpm")
    result: dict[str, dict] = {}

    for metric in metrics:
        values = []
        for r in history:
            try:
                val = float(r.get(metric, 0))
                values.append(val)
            except (ValueError, TypeError):
                continue

        if not values:
            continue

        values.sort()
        result[metric] = {
            "p50": _percentile(values, 50),
            "p90": _percentile(values, 90),
            "p95": _percentile(values, 95),
            "p99": _percentile(values, 99),
            "count": len(values),
            "mean": round(sum(values) / len(values), 6),
            "stddev": _stddev(values),
        }

    return result


def detect_seasonal_patterns(history: list[dict]) -> dict:
    """Detect daily and weekly patterns in metric history.

    Looks for consistent patterns in error rates and latencies across
    hours of the day and days of the week (e.g., Monday morning spikes,
    weekend lulls).

    Args:
        history: List of reading dicts with timestamp fields.

    Returns:
        Dict with has_daily_pattern, has_weekly_pattern, peak_hours,
        off_peak_hours, and details.
    """
    if len(history) < 24:  # Need at least 24 readings
        return {
            "has_daily_pattern": False,
            "has_weekly_pattern": False,
            "peak_hours": [],
            "off_peak_hours": [],
            "details": "Insufficient data for seasonal analysis.",
        }

    # Bucket error rates by hour of day (0-23)
    hourly_buckets: dict[int, list[float]] = {h: [] for h in range(24)}
    # Bucket by day of week (0=Monday, 6=Sunday)
    daily_buckets: dict[int, list[float]] = {d: [] for d in range(7)}

    for r in history:
        try:
            ts = datetime.fromisoformat(str(r.get("timestamp", "")))
            error_rate = float(r.get("error_rate", 0))
        except (ValueError, TypeError):
            continue

        hourly_buckets[ts.hour].append(error_rate)
        daily_buckets[ts.weekday()].append(error_rate)

    # Analyze hourly pattern
    hourly_avgs: dict[int, float] = {}
    for hour, vals in hourly_buckets.items():
        if vals:
            hourly_avgs[hour] = sum(vals) / len(vals)

    has_daily = False
    peak_hours: list[int] = []
    off_peak_hours: list[int] = []

    if len(hourly_avgs) >= 12:  # Need coverage across hours
        overall_avg = sum(hourly_avgs.values()) / len(hourly_avgs)
        if overall_avg > 0:
            # Peak hours: >1.5x average, Off-peak: <0.5x average
            for hour, avg in hourly_avgs.items():
                if avg > overall_avg * 1.5:
                    peak_hours.append(hour)
                elif avg < overall_avg * 0.5:
                    off_peak_hours.append(hour)

            # Pattern is significant if there's clear separation
            if peak_hours and off_peak_hours:
                has_daily = True

    # Analyze weekly pattern
    daily_avgs: dict[int, float] = {}
    for day, vals in daily_buckets.items():
        if vals:
            daily_avgs[day] = sum(vals) / len(vals)

    has_weekly = False
    if len(daily_avgs) >= 5:  # Need most days covered
        overall_avg = sum(daily_avgs.values()) / len(daily_avgs)
        if overall_avg > 0:
            max_day_avg = max(daily_avgs.values())
            min_day_avg = min(daily_avgs.values())
            # Weekly pattern if max day is >2x min day
            if max_day_avg > min_day_avg * 2 and min_day_avg > 0:
                has_weekly = True

    peak_hours.sort()
    off_peak_hours.sort()

    return {
        "has_daily_pattern": has_daily,
        "has_weekly_pattern": has_weekly,
        "peak_hours": peak_hours,
        "off_peak_hours": off_peak_hours,
        "details": _seasonal_summary(has_daily, has_weekly, peak_hours, daily_avgs),
    }


def detect_growth_trend(
    history: list[dict],
    metric: str = "throughput_rpm",
) -> dict:
    """Detect throughput growth trend using linear regression.

    Fits a simple linear trend to the metric over time and computes
    the growth rate and 4-week projection.

    Args:
        history: List of reading dicts with timestamp and metric fields.
        metric: Which metric to analyze (default: throughput_rpm).

    Returns:
        Dict with growth_rate_pct_per_week, is_growing, current, projected_4w, projected_30d.
    """
    if len(history) < 10:
        return {
            "growth_rate_pct_per_week": 0.0,
            "is_growing": False,
            "projected_4w": 0.0,
            "details": "Insufficient data for trend analysis.",
        }

    # Extract (timestamp_hours, value) pairs
    points: list[tuple[float, float]] = []
    base_time: datetime | None = None

    for r in history:
        try:
            ts = datetime.fromisoformat(str(r.get("timestamp", "")))
            val = float(r.get(metric, 0))
        except (ValueError, TypeError):
            continue

        if base_time is None:
            base_time = ts

        hours_elapsed = (ts - base_time).total_seconds() / 3600.0
        points.append((hours_elapsed, val))

    if len(points) < 10 or base_time is None:
        return {
            "growth_rate_pct_per_week": 0.0,
            "is_growing": False,
            "projected_4w": 0.0,
            "details": "Insufficient valid data points.",
        }

    # Simple linear regression: y = mx + b
    n = len(points)
    sum_x = sum(p[0] for p in points)
    sum_y = sum(p[1] for p in points)
    sum_xy = sum(p[0] * p[1] for p in points)
    sum_x2 = sum(p[0] * p[0] for p in points)

    denominator = n * sum_x2 - sum_x * sum_x
    if abs(denominator) < 1e-10:
        return {
            "growth_rate_pct_per_week": 0.0,
            "is_growing": False,
            "projected_4w": 0.0,
            "details": "Constant time series, no trend.",
        }

    slope = (n * sum_xy - sum_x * sum_y) / denominator  # change per hour
    intercept = (sum_y - slope * sum_x) / n

    # Current value estimate
    current_hours = points[-1][0]
    current_estimate = slope * current_hours + intercept
    if current_estimate <= 0:
        current_estimate = sum_y / n  # fallback to average

    # Growth rate per week (168 hours)
    weekly_change = slope * 168
    growth_rate_pct = round(
        (weekly_change / current_estimate) * 100 if current_estimate > 0 else 0.0,
        2,
    )

    # 4-week projection
    projected_hours = current_hours + 4 * 168
    projected_4w = max(0.0, round(slope * projected_hours + intercept, 2))

    return {
        "growth_rate_pct_per_week": growth_rate_pct,
        "is_growing": growth_rate_pct > 1.0,  # >1% weekly growth
        "current": round(current_estimate, 2),
        "projected_4w": projected_4w,
        "projected_30d": max(0.0, round(slope * (current_hours + 720) + intercept, 2)),
        "details": (
            f"Linear trend: {growth_rate_pct:+.2f}% per week. "
            f"Current ~{current_estimate:.1f}, projected 4w ~{projected_4w:.1f}."
        ),
    }


def exclude_incident_windows(
    history: list[dict],
    incidents: list[dict],
    buffer_minutes: int = 30,
) -> list[dict]:
    """Remove readings that overlap with incident time windows.

    This prevents incident-period degradation from polluting baseline
    calculations. Readings within the incident window (plus a buffer)
    are excluded.

    Args:
        history: List of reading dicts with timestamp fields.
        incidents: List of incident dicts with detected_at and
                   optionally resolved_at fields.
        buffer_minutes: Minutes of buffer before and after incident.

    Returns:
        Filtered history list with incident-window readings removed.
    """
    if not incidents:
        return list(history)

    # Build incident windows as (start, end) tuples
    windows: list[tuple[datetime, datetime]] = []
    buffer = timedelta(minutes=buffer_minutes)

    for inc in incidents:
        try:
            detected = datetime.fromisoformat(str(inc.get("detected_at", "")))
        except (ValueError, TypeError):
            continue

        start = detected - buffer

        resolved_str = inc.get("resolved_at", "")
        if resolved_str:
            try:
                resolved = datetime.fromisoformat(str(resolved_str))
                end = resolved + buffer
            except (ValueError, TypeError):
                # If no resolved_at, assume 2 hours
                end = detected + timedelta(hours=2) + buffer
        else:
            # Ongoing or unresolved: assume 2 hours from detection
            end = detected + timedelta(hours=2) + buffer

        windows.append((start, end))

    if not windows:
        return list(history)

    # Filter readings outside all incident windows
    filtered: list[dict] = []
    for r in history:
        try:
            ts = datetime.fromisoformat(str(r.get("timestamp", "")))
        except (ValueError, TypeError):
            # Keep readings with unparseable timestamps
            filtered.append(r)
            continue

        in_window = False
        for start, end in windows:
            if start <= ts <= end:
                in_window = True
                break

        if not in_window:
            filtered.append(r)

    return filtered


# ---------------------------------------------------------------------------
# Existing function (unchanged)
# ---------------------------------------------------------------------------


def analyze_baseline_shifts(
    histories: Mapping[tuple[str, str | None], list[dict]],
    now: datetime | None = None,
) -> list[dict]:
    """Analyze baseline trends for every (service, operation) history.

    ``histories`` are hourly readings from the SLI series
    (``sli_reads.baseline_histories``). Compares the most recent 7 days
    (``SHIFT_DAYS``) against the previous 7 days to detect improvements
    (tighten) or degradations (loosen).
    """
    shifts: list[dict] = []
    now = now or datetime.now(timezone.utc)
    current_start = now - timedelta(days=SHIFT_DAYS)
    previous_start = now - timedelta(days=2 * SHIFT_DAYS)

    for (service, op), history in histories.items():
        operation = op or ""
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
                    # As measured, for a notice's words: to 6 places an error rate under 0.00005% is none.
                    "previous_mean": previous_avg,
                    "current_mean": current_avg,
                    "change_pct": change_pct,
                    "reasoning": (
                        f"{metric} improved {abs(change_pct)}% "
                        f"(from {_format_metric(metric, previous_avg)} to "
                        f"{_format_metric(metric, current_avg)}). "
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
                    # As measured, for a notice's words: to 6 places an error rate under 0.00005% is none.
                    "previous_mean": previous_avg,
                    "current_mean": current_avg,
                    "change_pct": change_pct,
                    "reasoning": (
                        f"{metric} degraded {change_pct}% "
                        f"(from {_format_metric(metric, previous_avg)} to "
                        f"{_format_metric(metric, current_avg)}). "
                        f"Current SLO target may become unachievable."
                    ),
                })

    return shifts


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------


def _format_metric(metric: str, value: float) -> str:
    """A baseline reading in its unit: "0.12%" for error rate, "250ms" for p99."""
    return format_ms(value) if metric == "latency_p99_ms" else format_pct(value)


def _percentile(sorted_values: list[float], pct: int) -> float:
    """Compute the pct-th percentile from a pre-sorted list."""
    if not sorted_values:
        return 0.0
    k = (len(sorted_values) - 1) * (pct / 100.0)
    f = int(k)
    c = f + 1
    if c >= len(sorted_values):
        return round(sorted_values[-1], 6)
    d = k - f
    return round(sorted_values[f] + d * (sorted_values[c] - sorted_values[f]), 6)


def _stddev(values: list[float]) -> float:
    """Compute population standard deviation."""
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    variance = sum((v - mean) ** 2 for v in values) / len(values)
    return round(math.sqrt(variance), 6)


def _seasonal_summary(
    has_daily: bool,
    has_weekly: bool,
    peak_hours: list[int],
    daily_avgs: dict[int, float],
) -> str:
    """Build a human-readable seasonal pattern summary."""
    parts: list[str] = []

    if has_daily and peak_hours:
        hour_ranges = _format_hour_ranges(peak_hours)
        parts.append(f"Daily pattern detected. Peak hours: {hour_ranges}.")

    if has_weekly and daily_avgs:
        day_names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
        worst_day = max(daily_avgs, key=daily_avgs.get)  # type: ignore[arg-type]
        best_day = min(daily_avgs, key=daily_avgs.get)  # type: ignore[arg-type]
        parts.append(
            f"Weekly pattern detected. "
            f"Highest error rate: {day_names[worst_day]}, "
            f"lowest: {day_names[best_day]}."
        )

    if not parts:
        parts.append("No significant seasonal patterns detected.")

    return " ".join(parts)


def _format_hour_ranges(hours: list[int]) -> str:
    """Format a list of hours into ranges like '8-11, 14-16'."""
    if not hours:
        return ""

    ranges: list[str] = []
    start = hours[0]
    prev = hours[0]

    for h in hours[1:]:
        if h == prev + 1:
            prev = h
        else:
            if start == prev:
                ranges.append(f"{start}:00")
            else:
                ranges.append(f"{start}:00-{prev}:00")
            start = h
            prev = h

    if start == prev:
        ranges.append(f"{start}:00")
    else:
        ranges.append(f"{start}:00-{prev}:00")

    return ", ".join(ranges)


# ---------------------------------------------------------------------------
# Maintenance pattern detection
# ---------------------------------------------------------------------------


def detect_maintenance_patterns(history: list[dict]) -> list[dict]:
    """Detect recurring maintenance-like patterns in metric history.

    Looks for periodic spikes in error rate that suggest planned maintenance
    windows (e.g., weekly deploy windows, nightly batch jobs).

    Returns a list of detected patterns with suggested correction windows.
    """
    if len(history) < 20:
        return []

    patterns: list[dict] = []

    # Group readings by hour-of-week to find recurring spike patterns
    hourly_errors: dict[int, list[float]] = {}
    for entry in history:
        try:
            ts = datetime.fromisoformat(str(entry.get("timestamp", "")))
            error_rate = float(entry.get("error_rate", 0))
        except (ValueError, TypeError):
            continue
        hour_of_week = ts.weekday() * 24 + ts.hour
        hourly_errors.setdefault(hour_of_week, []).append(error_rate)

    if not hourly_errors:
        return []

    # Compute overall average error rate
    all_rates = [r for rates in hourly_errors.values() for r in rates]
    if not all_rates:
        return []
    overall_avg = sum(all_rates) / len(all_rates)
    if overall_avg <= 0:
        return []

    # Find hours where error rate is >3x the average (maintenance-like)
    spike_hours: list[int] = []
    for hour, rates in hourly_errors.items():
        avg = sum(rates) / len(rates)
        if avg > overall_avg * 3 and len(rates) >= 2:
            spike_hours.append(hour)

    if not spike_hours:
        return []

    # Group consecutive spike hours into windows
    spike_hours.sort()
    windows: list[tuple[int, int]] = []
    start = spike_hours[0]
    end = spike_hours[0]
    for h in spike_hours[1:]:
        if h == end + 1:
            end = h
        else:
            windows.append((start, end))
            start = h
            end = h
    windows.append((start, end))

    day_names = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    for win_start, win_end in windows:
        day_start = win_start // 24
        hour_start = win_start % 24
        hour_end = (win_end % 24) + 1

        patterns.append({
            "type": "recurring_maintenance",
            "day": day_names[day_start],
            "start_hour_utc": hour_start,
            "end_hour_utc": hour_end,
            "duration_hours": win_end - win_start + 1,
            "description": (
                f"Recurring error spike on {day_names[day_start]} "
                f"{hour_start}:00-{hour_end}:00 UTC "
                f"(~{(win_end - win_start + 1)}h window)"
            ),
            "suggested_correction_window": {
                "day_of_week": day_start,
                "start_hour_utc": hour_start,
                "end_hour_utc": hour_end,
            },
        })

    return patterns
