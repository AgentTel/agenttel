"""An availability card's reasoning says what the agent does with the rate it rests on.

    the rate: the normal error rate, or with no baseline the sample's 95% upper bound
        ├─ "The target leaves at least half its error budget at the normal error rate" (or "at that rate")
        │     ending, chosen by the target, not the rate:
        │       ├─ at the tier's maximum ─▶ ", capped at the {tier} tier maximum"
        │       ├─ at or under 99% ──────▶ ", rounded down to a 0.5-point step"
        │       └─ otherwise ────────────▶ none
        └─ over 5%: even 90%, the lowest an SLO accepts, leaves less than half, and the words say so

No availability reasoning talks of variance or headroom: the error rate's spread no longer moves the
target (``benchmarks.heuristic_availability_target``). A latency card's words are unchanged.
"""

from __future__ import annotations

import pytest

from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.agents.slo.benchmarks import get_benchmark_for_tier

TIERS = ("critical", "standard", "background")
HALF = "The target leaves at least half its error budget"
FLOOR = "The target is 90%, the lowest an SLO accepts:"


def _on_a_baseline(rate: float, tier: str = "standard") -> dict:
    return {
        "service": "svc", "operation": "GET /x", "tier": tier, "error_rate": rate, "baseline_error_rate": rate,
        "latency_p99_ms": 0,
    }


def _on_a_sample(requests: int, failed: int, tier: str = "standard") -> dict:
    """No baseline: the target rests on the aggregator window's spans."""
    return {
        "service": "svc", "operation": "GET /x", "tier": tier, "error_rate": failed / requests,
        "latency_p99_ms": 0, "computed_span_count": float(requests),
    }


def _availability(entry: dict) -> dict:
    [proposal] = [p for p in SloAgent()._heuristic_proposals([entry]) if p["type"] == "availability"]
    return proposal


# --- on a baseline --------------------------------------------------------------------------------------


def test_a_target_under_the_tiers_maximum_is_not_called_capped():
    """0.3% standard: 99.4%, well under the 99.9% maximum."""
    proposal = _availability(_on_a_baseline(0.003))

    assert proposal["target"] == 0.994
    assert proposal["reasoning"].startswith(
        "Availability SLO based on normal error rate 0.30%. "
        "The target leaves at least half its error budget at the normal error rate. ~99.40%"
    )
    assert "capped" not in proposal["reasoning"]


def test_a_target_rounded_to_a_step_says_so_though_the_normal_is_over_99():
    """0.8%: the normal is 99.2%, the target 98% (98.4% rounded down)."""
    proposal = _availability(_on_a_baseline(0.008))

    assert proposal["target"] == 0.98
    assert proposal["reasoning"].startswith(
        "Availability SLO based on normal error rate 0.80%. "
        "The target leaves at least half its error budget at the normal error rate, rounded down to a 0.5-point step. "
        "~98.00%"
    )


def test_a_target_at_the_tiers_maximum_is_called_capped():
    proposal = _availability(_on_a_baseline(0.0004))

    assert proposal["target"] == 0.999
    assert proposal["reasoning"].startswith(
        "Availability SLO based on normal error rate 0.04%. "
        "The target leaves at least half its error budget at the normal error rate, capped at the standard tier maximum. "
    )


def test_a_baseline_over_5_percent_gets_the_floor_and_says_it_leaves_less_than_half():
    proposal = _availability(_on_a_baseline(0.06))

    assert proposal["target"] == 0.9
    assert proposal["reasoning"].startswith(
        "Availability SLO based on normal error rate 6.00%. "
        "The target is 90%, the lowest an SLO accepts: at the normal error rate it leaves less than half its error budget. "
    )
    assert HALF not in proposal["reasoning"]


def test_at_5_percent_90_leaves_exactly_half():
    proposal = _availability(_on_a_baseline(0.05))

    assert proposal["target"] == 0.9
    assert proposal["reasoning"].startswith(
        "Availability SLO based on normal error rate 5.00%. "
        "The target leaves at least half its error budget at the normal error rate, rounded down to a 0.5-point step. "
    )


# --- on a sample ----------------------------------------------------------------------------------------


def test_a_sample_over_5_percent_gets_the_floor_and_says_it_leaves_less_than_half():
    """6,000 failed of 100,000: at most 6.28%, which 90% leaves less than half of."""
    proposal = _availability(_on_a_sample(100_000, 6_000))

    assert proposal["target"] == 0.9
    assert proposal["reasoning"].startswith(
        "Availability SLO based on 6,000 failed of 100,000 requests: at 95% confidence the error rate is at most 6.28%. "
        "The target is 90%, the lowest an SLO accepts: at that rate it leaves less than half its error budget. "
    )
    assert HALF not in proposal["reasoning"]


def test_a_sample_under_the_maximum_has_no_ending():
    proposal = _availability(_on_a_sample(5_337, 8))

    assert proposal["reasoning"].startswith(
        "Availability SLO based on 8 failed of 5,337 requests: at 95% confidence the error rate is at most 0.36%. "
        "The target leaves at least half its error budget at that rate. ~99.29%"
    )


# --- every availability card ------------------------------------------------------------------------------

ENTRIES = [
    *[(f"baseline {rate}", rate, None) for rate in (0.0, 0.0002, 0.0004, 0.0015, 0.003, 0.008, 0.0211, 0.05, 0.06, 0.09)],
    *[(f"sample {failed} of {requests}", None, (requests, failed)) for requests, failed in (
        (1_000, 0), (5_337, 8), (72_000, 3), (100_000, 0), (40_000, 310), (100_000, 1_600), (100_000, 6_000),
    )],
]


@pytest.mark.parametrize("tier", TIERS)
@pytest.mark.parametrize(("name", "rate", "sample"), ENTRIES, ids=[e[0] for e in ENTRIES])
def test_no_availability_reasoning_talks_of_variance_or_headroom_and_its_ending_is_the_targets(name, rate, sample, tier):
    entry = _on_a_baseline(rate, tier) if sample is None else _on_a_sample(*sample, tier=tier)
    proposal = _availability(entry)
    reasoning, target = proposal["reasoning"], round(proposal["target"], 4)

    assert "variance" not in reasoning.lower() and "headroom" not in reasoning.lower()
    assert (HALF in reasoning) != (FLOOR in reasoning)
    assert ("capped at the" in reasoning) == (target >= get_benchmark_for_tier(tier)["availability_target"])
    if FLOOR not in reasoning:
        assert ("0.5-point step" in reasoning) == ("capped at the" not in reasoning and target <= 0.99)


# --- latency -------------------------------------------------------------------------------------------


def test_a_latency_card_keeps_its_words():
    entry = {**_on_a_baseline(0.003), "latency_p99_ms": 120.0}
    [proposal] = [p for p in SloAgent()._heuristic_proposals([entry]) if p["type"] == "latency"]

    assert proposal["reasoning"].startswith("Latency SLO based on normal p99 of 120 ms with dynamic ")
    assert "% headroom (variance-adjusted). " in proposal["reasoning"]
