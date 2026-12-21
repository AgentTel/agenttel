"""Baselines: the median of hourly values over the trailing week.

    sli_series(now − 7 days, now, 1 h) ──▶ the hours with requests ──▶ the median of each value,
                                           once BASELINE_MIN_HOURS such hours have one
        an SLO's normal error rate, for a quiet operation (``sli_baselines``):
        hourly median 0, requests on QUIET_MIN_DAYS days or more, and under one
        failure expected in a typical hour ──▶ the median of the daily rates instead

The sketch aggregator takes the server's baselines this way over every span (``computed_baseline_*``,
``hourly_baselines``), and the SLO agent takes a proposal's normals over what its SLO would count
(``reads.baseline_normals``, ``sli_baselines``). Both read the same hours, so for an operation whose
spans all count they're the same figure, except a quiet operation's error rate. A median ignores a
short incident where a mean would be dragged up by it.

A quiet operation's hourly median can say less than it seems. At 60 requests an hour failing 1%, most
hours have no failure (0.99^60 is 55%), so the median is 0 and the agent would offer 99.9%, which that
operation burns at 10 times. Where under one failure is expected in a typical hour, a clean hour
proves nothing, so the normal is read over days: the median of each day's rate. A median of days still
leaves out a short outage, as the hourly one does, once there are enough days (QUIET_MIN_DAYS).
"""

from __future__ import annotations

import statistics
from collections.abc import Iterable
from datetime import datetime, timedelta

from agenttel_server.models.telemetry_store import SliBucket
from agenttel_server.platform.telemetry_store.series import HOUR, floor_to

BASELINE_WINDOW_DAYS = 7
BASELINE_MIN_HOURS = 24
# Days with requests a quiet operation's daily median needs (``sli_baselines``). An outage of up to 24
# hours touches at most 2 of the days, so it can't be the median of 5; of 3 it can. The same argument
# as for hours (``PROPOSAL_MIN_NORMAL_HOURS``, platform/benchmarks.py).
QUIET_MIN_DAYS = 5
DAY_HOURS = 24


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


def sli_baselines(hours: Iterable[SliBucket], now: datetime) -> dict[str, float]:
    """``hourly_baselines`` for an SLO's normals (``reads.baseline_normals``), the hours those of
    ``baseline_window(now)``; for a quiet operation the error rate is the median of its daily rates.

    That takes all of these: the hourly median is 0; requests came on QUIET_MIN_DAYS days or more; and
    the requests of the median hour (of the hours with requests) times the daily median are under 1,
    so less than one failure is expected an hour and a clean hour proves nothing. At one or more the
    failures come in bursts, and the hourly median stands. Days are blocks of 24 clock hours counted
    back from the hour going on; the week's oldest hour, its 169th, joins the oldest block. A block
    with no requests isn't a day. A day's rate is its failed requests over its requests."""
    hours = [hour for hour in hours if in_baseline_week(hour.start, now)]
    baselines = hourly_baselines(hours)
    if baselines.get("error_rate") != 0.0:
        return baselines
    last_day = BASELINE_WINDOW_DAYS - 1
    days: dict[int, tuple[float, float]] = {}
    for hour in hours:
        if hour.total <= 0:
            continue
        back = int((floor_to(now, HOUR) - hour.start) / HOUR)
        day = min(back // DAY_HOURS, last_day)
        total, errors = days.get(day, (0.0, 0.0))
        days[day] = (total + hour.total, errors + min(hour.errors, hour.total))
    if len(days) < QUIET_MIN_DAYS:
        return baselines
    daily = float(statistics.median(errors / total for total, errors in days.values()))
    typical_hour = float(statistics.median(hour.total for hour in hours if hour.total > 0))
    if typical_hour * daily >= 1:
        return baselines
    return {**baselines, "error_rate": daily}
