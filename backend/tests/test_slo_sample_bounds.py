"""The sample maths behind an availability target with no baseline (agents/slo/sample.py).

    error_rate_upper_bound / error_rate_lower_bound   95% bounds that hold however often a growing
                                                      sample is read (a confidence sequence)
    sample_decides     they say which side of the tier's lowest typical target it's on, and below it
                       the target is measured to a 0.5-point step
    supported_availability, cap_to_sample             no target above 1 − the upper bound

The agent reads an operation's sample every cycle as it grows, so its bounds have to hold at every
look, not at one: at the true rate, each is a martingale with expectation 1 (Ville's inequality).
Single-look references are scipy.stats.beta.ppf(0.95, x + 1, n − x) and beta.ppf(0.05, x, n − x + 1)
(Clopper-Pearson): the bounds here are wider.
"""

from __future__ import annotations

import math
import random

import pytest

from agenttel_server.agents.slo.sample import (
    _log_mixture_lower,
    _log_mixture_upper,
    availability_sample,
    cap_to_sample,
    error_rate_lower_bound,
    error_rate_upper_bound,
    sample_decides,
    supported_availability,
    tier_floor,
)


def _log_binomial_pmf(k: int, n: int, p: float) -> float:
    return math.lgamma(n + 1) - math.lgamma(k + 1) - math.lgamma(n - k + 1) + k * math.log(p) + (n - k) * math.log1p(-p)


@pytest.mark.parametrize(("requests", "rate"), [(60, 0.05), (200, 0.005), (900, 0.004), (500, 0.3)])
def test_the_bounds_rest_on_martingales_that_average_one(requests, rate):
    """What makes the bounds hold at every look (Ville's inequality): at the true rate, each mixture's
    expectation over the sample is 1, at every sample size. So the chance it ever reaches 20, and the
    rate ever falls outside its bound, is at most 1 in 20."""
    upper = sum(math.exp(_log_binomial_pmf(k, requests, rate) + _log_mixture_upper(rate, k, requests)) for k in range(requests + 1))
    lower = sum(math.exp(_log_binomial_pmf(k, requests, rate) + _log_mixture_lower(rate, k, requests)) for k in range(requests + 1))

    assert upper == pytest.approx(1.0, rel=1e-9)
    assert lower == pytest.approx(1.0, rel=1e-9)


@pytest.mark.parametrize("requests", [60, 182, 600, 901, 4_512, 100_000])
def test_with_no_failures_the_upper_bound_is_the_mixtures_closed_form(requests):
    """With 0 failed of n, M⁺(p) = (1 − (1 − p)ⁿ⁺¹) / ((n + 1)·p·(1 − p)ⁿ), and the bound is where it's 20:
    about 4.5/n, where a single look's bound (the rule of three) is about 3/n."""
    u = error_rate_upper_bound(0, requests)

    assert (1 - (1 - u) ** (requests + 1)) / ((requests + 1) * u * (1 - u) ** requests) == pytest.approx(20.0, rel=1e-9)
    assert 4.3 < u * requests < 4.6
    assert u > 1 - 0.05 ** (1 / requests)  # the single look's
    assert error_rate_lower_bound(0, requests) == 0.0


@pytest.mark.parametrize(("failed", "requests", "single_look_upper", "single_look_lower"), [
    (1, 182, 0.02579862928926274, None),
    (8, 5_337, 0.00270300704349857, 0.0007461025742987995),
    (16, 1_000, 0.02420022583124934, 0.010061014595940894),
    (3, 658, 0.011741168235310254, None),
    (2, 1_300, None, 0.00027342282102907697),
    (1_000, 10_000_000, 0.00010536002982477836, None),
    (0.12, 60, 0.052370256051618026, None),  # weighted counts needn't be whole
])
def test_the_bounds_are_wider_than_a_single_looks(failed, requests, single_look_upper, single_look_lower):
    upper, lower = error_rate_upper_bound(failed, requests), error_rate_lower_bound(failed, requests)

    assert lower < failed / requests < upper
    if single_look_upper is not None:
        assert upper > single_look_upper
    if single_look_lower is not None:
        assert lower < single_look_lower


def test_the_bounds_at_the_edges():
    assert error_rate_upper_bound(0, 0) == 1.0
    assert error_rate_lower_bound(0, 0) == 0.0
    assert error_rate_upper_bound(50, 50) == 1.0
    assert 0.0 < error_rate_lower_bound(50, 50) < 1.0
    assert error_rate_upper_bound(80, 50) == 1.0  # more failures than requests reads as all of them
    assert error_rate_upper_bound(3, 1_000_000_000) < 2e-8  # a billion requests: no underflow, no hang


def test_more_requests_narrow_the_bound_and_more_failures_raise_it():
    assert error_rate_upper_bound(2, 1_000) < error_rate_upper_bound(2, 500)
    assert error_rate_upper_bound(3, 1_000) > error_rate_upper_bound(2, 1_000)
    assert error_rate_lower_bound(3, 1_000) > error_rate_lower_bound(2, 1_000)


def _entry(requests: float, failed: float, tier: str = "standard", **extra) -> dict:
    return {"tier": tier, "computed_span_count": float(requests), "error_rate": failed / requests if requests else 0.0, **extra}


def _first_decision(rng: random.Random, rate: float, tier: str, per_look: int, looks: int) -> str | None:
    """Read a growing sample every ``per_look`` requests, as the agent does every cycle; which side its
    first decision is on, if any."""
    requests = failed = 0
    for _ in range(looks):
        failed += sum(1 for _ in range(per_look) if rng.random() < rate)
        requests += per_look
        if sample_decides(_entry(requests, failed, tier)):
            return "above" if 1 - error_rate_upper_bound(failed, requests) >= tier_floor(tier) else "below"
    return None


def test_an_operation_on_the_line_is_rarely_decided_however_often_it_is_looked_at():
    """An operation failing exactly 0.5% of its requests at standard tier, looked at every minute for
    2 hours at a request a second. A bound for one look decided it in about half of all runs, on
    whichever early stretch looked lucky, and a card on either side is one the 95% is there to
    prevent. These bounds hold that to 5% each way, whatever the number of looks."""
    rng = random.Random(20261204)
    runs = 150
    decided = [_first_decision(rng, 0.005, "standard", per_look=60, looks=120) for _ in range(runs)]

    assert decided.count("above") <= 0.05 * runs
    assert decided.count("below") <= 0.05 * runs


@pytest.mark.parametrize(("tier", "floor", "deciding"), [
    # The fewest clean requests whose 95% bound reaches the tier's lowest typical target.
    ("critical", 0.999, 4_512),
    ("standard", 0.995, 901),
    ("background", 0.95, 88),
])
def test_a_clean_sample_decides_at_the_tiers_lowest_typical_target(tier, floor, deciding):
    assert tier_floor(tier) == floor
    assert sample_decides(_entry(deciding, 0, tier)) is True
    assert sample_decides(_entry(deciding - 1, 0, tier)) is False


def test_a_sample_decides_below_the_floor_once_its_target_is_measured_to_a_step():
    """Below the tier's range a card waits until the target from the bound is within one 0.5-point step
    of the target from the measured rate: until then, the target would say how few requests there were."""
    assert sample_decides(_entry(100_000, 1_600)) is True  # 1.6%: 96.5% by the bound and by the rate
    assert sample_decides(_entry(10_000, 160)) is False  # 95.5% by the bound against 96.5%
    assert sample_decides(_entry(1_000, 16)) is False  # below 99.5%, but 93.5% by the bound against 96.5%
    assert sample_decides(_entry(150, 3)) is False  # 90% against 96%
    assert sample_decides(_entry(61, 1)) is False  # 1 in 61 could be a 99.9% operation
    assert sample_decides(_entry(1_000, 5)) is False  # 0.5%, right on the line: can't tell yet


def test_a_sample_supporting_no_target_an_slo_accepts_doesnt_decide():
    """90% is the lowest availability target an SLO takes."""
    assert sample_decides(_entry(10_000, 1_100)) is False
    assert sample_decides(_entry(90, 3)) is False  # 3.3% measured, but the bound is at 11.4%


def test_a_baseline_needs_no_sample():
    assert sample_decides(_entry(10, 0, baseline_error_rate=0.001)) is True
    assert availability_sample(_entry(10, 0, baseline_error_rate=0.001)) is None
    assert supported_availability(_entry(10, 0, baseline_error_rate=0.001)) is None


def test_the_slis_counts_come_before_the_aggregators():
    entry = _entry(60, 18, sli_requests=1_000.0, sli_errors=2.0, sli_error_rate=0.002)
    assert availability_sample(entry) == (1_000.0, 2.0)
    assert availability_sample(_entry(60, 0, sli_error_rate=0.05)) == (60.0, pytest.approx(3.0))
    assert availability_sample({"tier": "standard", "throughput_rpm": 600.0}) is None  # no count in yet


def test_the_supported_target_is_rounded_down():
    assert 1 - error_rate_upper_bound(0, 1_000) == pytest.approx(0.995498, abs=1e-6)
    assert supported_availability(_entry(1_000, 0)) == 0.9954


def test_cap_to_sample_lowers_only_availability_targets_over_what_the_sample_supports():
    entries = {("s", "a"): _entry(1_000, 0), ("s", "b"): _entry(60, 0, baseline_error_rate=0.0005)}
    proposals = [
        {"service": "s", "operation": "a", "type": "availability", "target": 0.999, "baseline": 1.0,
         "headroom_pct": 0.1, "reasoning": "Why.", "industry_comparison": "In line."},
        {"service": "s", "operation": "a", "type": "availability", "target": 0.99, "reasoning": "Low."},
        {"service": "s", "operation": "a", "type": "latency", "target": 250.0, "reasoning": "Fast."},
        {"service": "s", "operation": "a", "type": "availability", "target": 99.9, "reasoning": "Percent."},
        {"service": "s", "operation": "b", "type": "availability", "target": 0.999, "reasoning": "Baseline."},
        {"service": "s", "operation": "c", "type": "availability", "target": 0.999, "reasoning": "Unknown."},
    ]

    lowered, *kept = cap_to_sample(proposals, entries)

    assert lowered == {
        "service": "s", "operation": "a", "type": "availability", "target": 0.9954, "baseline": 1.0,
        "headroom_pct": 0.5,
        "reasoning": "Why. Lowered from 99.9% to 99.54%, the most that 0 failed of 1,000 requests support at 95% confidence.",
    }
    assert kept == proposals[1:]
