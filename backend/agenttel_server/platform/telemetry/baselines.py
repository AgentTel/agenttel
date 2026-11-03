"""Baselines: the median of hourly values over the trailing week.

    sli_series(now − 7 days, now, 1 h) ──▶ the hours with requests ──▶ the median of each value,
                                           once BASELINE_MIN_HOURS such hours have one

The sketch aggregator takes the server's baselines this way over every span (``computed_baseline_*``),
and the SLO agent takes a proposal's normals this way over what its SLO would count
(``reads.baseline_normals``). Both read the same hours, so for an operation whose spans all count
they're the same figure. A median ignores a short incident where a mean would be dragged up by it.
"""

from __future__ import annotations

import statistics
from collections.abc import Iterable
from datetime import datetime, timedelta

from agenttel_server.models.telemetry_store import SliBucket
from agenttel_server.platform.telemetry_store.series import HOUR, floor_to

BASELINE_WINDOW_DAYS = 7
BASELINE_MIN_HOURS = 24


def baseline_window(now: datetime) -> tuple[datetime, datetime]:
    """The range a baseline reads at ``now``. Hourly, the series starts at the hour holding its
    start, read whole, and ends with the hour holding ``now``, so far."""
    return now - timedelta(days=BASELINE_WINDOW_DAYS), now


def in_baseline_week(hour: datetime, now: datetime) -> bool:
    """Whether the hourly bucket starting at ``hour`` is one ``baseline_window(now)`` reads."""
    return floor_to(baseline_window(now)[0], HOUR) <= hour <= floor_to(now, HOUR)


def hourly_baselines(hours: Iterable[SliBucket]) -> dict[str, float]:
    """``error_rate`` and ``latency_p99_ms``: each the median over the hours with requests (with a
    p99, for latency), once there are BASELINE_MIN_HOURS of them. ``statistics.median`` takes the mean
    of the two middle hours of an even count."""
    busy = [hour for hour in hours if hour.total > 0]
    values = {
        "error_rate": [hour.errors / hour.total for hour in busy],
        "latency_p99_ms": [hour.latency_p99_ms for hour in busy if hour.latency_p99_ms is not None],
    }
    return {
        name: float(statistics.median(hourly))
        for name, hourly in values.items() if len(hourly) >= BASELINE_MIN_HOURS
    }
