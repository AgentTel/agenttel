"""``baselines.sli_baselines``: a quiet operation's normal error rate, the median of its days.

Hours are counted back from the hour going on, each day a block of 24 of them; the week's oldest hour,
back 168, joins the seventh. The agent's proposals on these rules are in test_slo_quiet_operation_targets.py.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.models.telemetry_store import SliBucket
from agenttel_server.platform.telemetry.baselines import (
    QUIET_MIN_DAYS,
    hourly_baselines,
    sli_baselines,
)
from tests.test_slo_quiet_operation_targets import FAILING, _steady

HOUR = timedelta(hours=1)
AT = datetime(2026, 11, 1, 12, 40, tzinfo=timezone.utc)


def _week(now: datetime, counts: Callable[[int], tuple[float, float]], hours: range = range(0, 169)) -> list[SliBucket]:
    """The buckets of ``hours``: ``counts(back)``, (requests, failed), ``back`` hours before the one going on."""
    on_the_hour = now.replace(minute=0, second=0, microsecond=0)
    return [
        SliBucket(start=on_the_hour - back * HOUR, total=total, errors=failed, latency_p99_ms=100.0 if total else None)
        for back in hours
        for total, failed in [counts(back)]
    ]


def test_a_quiet_operations_normal_is_the_median_of_its_days():
    at = datetime(2026, 11, 1, 12, 40, tzinfo=timezone.utc)
    hours = _week(at, _steady(60))

    assert hourly_baselines(hours)["error_rate"] == 0.0
    assert sli_baselines(hours, at)["error_rate"] == pytest.approx(14 / 1440)
    assert set(sli_baselines(hours, at)) == set(hourly_baselines(hours))  # only the error rate changes


def test_the_weeks_oldest_hour_joins_the_oldest_day():
    """With the hour going on, the week is 169 hours: the oldest, back 168, is the seventh day's 25th.
    Days 1 to 4 have no failure, and days 5 to 7 fail, back 168 too: alone, it would be an eighth day,
    and the median of 8 would be the mean of a clean day and a failing one."""
    at = datetime(2026, 11, 1, 12, 40, tzinfo=timezone.utc)
    hours = _week(at, lambda back: (60.0, 2.0 if back >= 96 and (back % 24 in FAILING or back == 168) else 0.0))

    assert sli_baselines(hours, at)["error_rate"] == 0.0  # 4 clean days of 7


def test_a_block_with_no_requests_isnt_a_day():
    at = datetime(2026, 11, 1, 12, 40, tzinfo=timezone.utc)
    # Requests in the first 2 days and the last 2 (the 169th hour with them): 4 days, under QUIET_MIN_DAYS.
    four_days = _week(at, lambda back: (0.0, 0.0) if 48 <= back < 120 else _steady(60)(back))

    assert QUIET_MIN_DAYS == 5
    assert sli_baselines(four_days, at)["error_rate"] == 0.0


def test_at_one_failure_expected_an_hour_the_hourly_median_stands():
    """1,000 an hour with 3 failed in each of 8 hours a day: 0.1%, one failure expected an hour."""
    at = datetime(2026, 11, 1, 12, 40, tzinfo=timezone.utc)
    hours = _week(at, lambda back: (1000.0, 3.0 if back % 24 < 8 else 0.0))

    assert sli_baselines(hours, at)["error_rate"] == 0.0


def test_hours_outside_the_week_arent_read():
    """In the week, 3 days fail and 4 are clean. Hours from before it, read, would join its oldest day
    and make 4 days of 7 fail."""
    week = _week(AT, lambda back: (60.0, 2.0 if back < 72 and back % 24 in FAILING else 0.0))
    before = _week(AT, lambda back: (60.0, 30.0 if back % 24 in FAILING else 0.0), hours=range(169, 265))

    assert sli_baselines(week + before, AT) == sli_baselines(week, AT) == {"error_rate": 0.0, "latency_p99_ms": 100.0}
