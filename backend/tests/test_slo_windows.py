"""SLO maths over the SLI series (agents/slo/windows.py), checked against hand-computed values."""

from __future__ import annotations

from datetime import timedelta

import pytest

from agenttel_server.core.benchmarks import BURN_RATE_ALERT_WINDOWS
from agenttel_server.platform.slo.status import slice_status
from agenttel_server.platform.slo.windows import (
    BurnAlertWindow,
    Counts,
    WindowWalk,
    alert_windows,
    bad_ratio,
    budget_minutes_remaining,
    budget_remaining,
    burn_alerts,
    burn_rate,
    even_window,
    needed_windows,
    without,
)

TARGET = 0.999  # 0.1 % of requests may fail


def test_burn_rate_is_the_bad_ratio_over_the_allowed_ratio():
    assert burn_rate(Counts(total=10_000, bad=20), TARGET) == pytest.approx(2.0)
    assert burn_rate(Counts(total=10_000, bad=10), TARGET) == pytest.approx(1.0)


def test_burn_rate_is_request_weighted_with_float_sampling_weights():
    # 1-in-10 head sampling: each kept span weighs 10.
    assert burn_rate(Counts(total=2_500.0, bad=12.5), TARGET) == pytest.approx(5.0)


@pytest.mark.parametrize("counts", [Counts(0.0, 0.0), Counts(0.0, 3.0)])
def test_no_requests_is_no_data_not_zero(counts):
    assert bad_ratio(counts) is None
    assert burn_rate(counts, TARGET) is None
    assert budget_remaining(counts, TARGET) is None
    assert slice_status(counts, TARGET) == "no_data"


def test_budget_remaining_over_the_slo_window():
    # Half the allowed errors over the window: half the budget left.
    assert budget_remaining(Counts(total=1_000_000, bad=500), TARGET) == pytest.approx(0.5)
    assert budget_remaining(Counts(total=1_000_000, bad=3_000), TARGET) == 0.0  # spent, not negative


def test_budget_minutes_remaining():
    # 50 % of a 0.1 % budget over 30 days = 21.6 minutes of full outage.
    assert budget_minutes_remaining(0.5, TARGET, 30) == pytest.approx(21.6)
    assert budget_minutes_remaining(None, TARGET, 30) is None


def test_correction_windows_count_as_neither_requests_nor_errors():
    month = Counts(total=1_000_000, bad=1_400)
    outage_during_maintenance = Counts(total=50_000, bad=1_000)
    remaining = budget_remaining(without(month, [outage_during_maintenance]), TARGET)
    assert remaining == pytest.approx(1 - (400 / 950_000) / 0.001)


def test_without_never_goes_negative():
    assert without(Counts(10.0, 1.0), [Counts(10.000001, 1.0)]) == Counts(0.0, 0.0)


def test_alert_fires_only_when_long_and_short_windows_both_burn():
    windows = [BurnAlertWindow("critical", timedelta(hours=1), timedelta(minutes=5), 14.4)]
    hour, five_min = timedelta(hours=1), timedelta(minutes=5)

    fast_burn = {hour: Counts(10_000, 150), five_min: Counts(1_000, 20)}  # 15× and 20×
    (alert,) = burn_alerts(fast_burn, TARGET, windows)
    assert alert["severity"] == "critical"
    assert alert["long_burn_rate"] == pytest.approx(15.0)

    recovered = {hour: Counts(10_000, 150), five_min: Counts(1_000, 0)}  # long still high, short calm
    assert burn_alerts(recovered, TARGET, windows) == []

    quiet = {hour: Counts(10_000, 150), five_min: Counts(0, 0)}  # no traffic in the short window
    assert burn_alerts(quiet, TARGET, windows) == []


def test_the_benchmark_table_converts_and_lists_every_window():
    windows = alert_windows(BURN_RATE_ALERT_WINDOWS)
    assert [w.severity for w in windows] == [row["severity"] for row in BURN_RATE_ALERT_WINDOWS]
    assert timedelta(hours=72) in needed_windows(windows)
    assert timedelta(minutes=5) in needed_windows(windows)


def _allowed_ratio_walk(hours_of_burn: list[tuple[int, float]], volume: float = 100.0) -> WindowWalk:
    """A window from (hours, burn) spans, oldest first, at an objective of 99%."""
    leaving = [Counts(volume, burn * 0.01 * volume) for hours, burn in hours_of_burn for _ in range(hours)]
    return WindowWalk(Counts(sum(c.total for c in leaving), sum(c.bad for c in leaving)), leaving, 0.99)


def test_a_steady_burn_of_1_or_under_never_gets_there():
    for burn in (0.0, 0.57, 1.0):
        assert _allowed_ratio_walk([(720, burn)]).hours_left(burn, 100.0) is None


def test_a_walk_is_spent_at_once_when_it_already_is():
    assert _allowed_ratio_walk([(720, 1.2)]).hours_left(2.0, 100.0) == 0.0


def test_nothing_arriving_or_no_rate_runs_nothing_out():
    assert _allowed_ratio_walk([(720, 0.5)]).hours_left(2.0, 0.0) is None
    assert _allowed_ratio_walk([(720, 0.5)]).hours_left(None, 100.0) is None


def test_every_hour_goes_once_a_burn_over_1_holds_for_the_window():
    assert _allowed_ratio_walk([(720, 0.5)]).hours_left(1.001, 100.0) <= 720


def test_a_fresh_burst_leaves_nothing_old_behind_it():
    # Clean for 26 days, then 94% of the budget in the last 4: nothing bad leaves, so it's the burn alone.
    window = _allowed_ratio_walk([(624, 0.0), (96, 7.05)])
    hours = window.hours_left(1.05, 100.0)
    assert hours == pytest.approx((1 - 7.05 * 96 / 720) * 720 / 1.05, rel=0.01)


def test_an_old_burst_about_to_leave_gives_its_budget_back():
    # The same budget spent, leaving within a day: the budget then outlasts the fresh burst's by far.
    old = _allowed_ratio_walk([(24, 28.2), (696, 0.0)])
    fresh = _allowed_ratio_walk([(696, 0.0), (24, 28.2)])
    assert old.hours_left(1.5, 100.0) > 10 * fresh.hours_left(1.5, 100.0)


def test_hours_before_an_operation_had_traffic_have_nothing_to_subtract():
    young = WindowWalk(Counts(12_000.0, 90.0), [Counts(0.0, 0.0)] * 600 + [Counts(100.0, 0.75)] * 120, 0.99)
    # Nothing leaves: 90 + 2t bad of 12,000 + 100t requests reaches 1% at t = 30.
    assert young.hours_left(2.0, 100.0) == pytest.approx(30, rel=0.01)


def test_a_rate_only_being_supposed_reads_an_even_window():
    assert even_window(0.5, 30).hours_left(2.0, 1.0) == pytest.approx(240.0)
    assert even_window(0.5, 30).hours_left(1.0, 1.0) is None


def test_an_even_window_has_room_for_any_burn():
    # All of it failing at a 99.9% objective is a burn of 1000. At an allowed share of 1%, 500 read 3.62 h.
    assert even_window(0.5, 30).hours_left(500.0, 1.0) == pytest.approx(0.5 * 720 / 499.5)
    assert even_window(0.5, 30).hours_left(5000.0, 1.0) == pytest.approx(0.5 * 720 / 4999.5)


@pytest.mark.parametrize(("errors", "status"), [(5, "healthy"), (10, "healthy"), (50, "at_risk"), (200, "breached")])
def test_status_from_the_burn_rate(errors, status):
    assert slice_status(Counts(10_000, errors), TARGET) == status


def _sum(weights: list[float]) -> float:
    total = 0.0
    for weight in weights:
        total += weight
    return total


def _drifted(weight: float) -> tuple[float, float]:
    """The same fractional weights summed in two orders, as a store's window and a correction's
    buckets are: equal counts a hair apart, the larger first."""
    weights = [weight * (1 + i % 7) for i in range(10_000)]
    a, b = _sum(sorted(weights)), _sum(sorted(weights, reverse=True))
    assert a != b, "the two sums should drift, or this tests nothing"
    return max(a, b), min(a, b)


@pytest.mark.parametrize("weight", [1 / 3, 1 / 7, 1 / 0.003])
def test_a_window_fully_inside_a_correction_has_no_data_not_a_burn_from_dust(weight):
    whole, part = _drifted(weight)

    left = without(Counts(whole, whole), [Counts(part, part)])

    assert left == Counts(0.0, 0.0)
    assert burn_rate(left, TARGET) is None  # not 1000x of nothing


def test_requests_left_with_only_dust_of_errors_have_no_errors():
    whole, part = _drifted(1 / 3)

    assert without(Counts(1_000.0, whole), [Counts(400.0, part)]) == Counts(600.0, 0.0)


@pytest.mark.parametrize("left", [0.25, 1 / 3, 1.0, 2.5])
def test_a_real_small_count_stays_however_big_the_correction(left):
    """A few fractional sampling weights left over a big correction, on requests and errors."""
    counts = without(Counts(1_000_000 + left, 1_000 + left), [Counts(1_000_000, 1_000)])

    assert counts.total == pytest.approx(left)
    assert counts.bad == pytest.approx(left)
    assert without(Counts(left, left), []) == Counts(left, left)  # no correction, nothing to clear
