"""SLO fallback targets (no-LLM path) against the eval scenarios' expected ranges.

The nightly eval runs the full agent with a real LLM. These tests pin the
heuristic that runs when there is no LLM key or the LLM is unavailable, using
the same scenario data, so a regression shows up in normal CI.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from agenttel_server.agents.slo.benchmarks import (
    compare_target_to_industry,
    compute_dynamic_headroom,
    get_benchmark_for_tier,
    heuristic_availability_target,
    heuristic_latency_target,
)

_SCENARIOS = yaml.safe_load(
    (Path(__file__).parents[1] / "evals" / "scenarios" / "slo_proposals.yaml").read_text()
)["scenarios"]

_OPERATIONS = [
    pytest.param(scenario, service.get("tier", "standard"), operation, id=f"{scenario['id']}:{operation['name']}")
    for scenario in _SCENARIOS
    for service in scenario["seed"].get("services", [])
    for operation in service.get("operations", [])
]


@pytest.mark.parametrize(("scenario", "tier", "operation"), _OPERATIONS)
def test_availability_target_within_expected_range(scenario, tier, operation):
    metrics = operation["metrics"]
    target, _ = heuristic_availability_target(
        metrics["error_rate"], metrics.get("baseline_error_rate"), 0.0, tier
    )

    assert target < 1.0, "a 100% target leaves zero error budget"
    bounds = scenario["expected"].get("availability_target")
    if bounds:
        assert bounds["min"] <= target * 100 <= bounds["max"]


@pytest.mark.parametrize(("scenario", "tier", "operation"), _OPERATIONS)
def test_latency_target_within_expected_range(scenario, tier, operation):
    metrics = operation["metrics"]
    target_ms, _ = heuristic_latency_target(
        metrics["latency_p99_ms"], metrics.get("baseline_latency_p99_ms"), 0.0, tier
    )

    bounds = scenario["expected"].get("latency_target_p99_ms")
    if bounds:
        assert bounds["min"] <= target_ms <= bounds["max"]


@pytest.mark.parametrize(
    ("tier", "ceiling"),
    [("critical", 0.9999), ("standard", 0.999), ("background", 0.99)],
)
def test_error_free_operation_gets_tier_ceiling_not_100(tier, ceiling):
    target, normal = heuristic_availability_target(0.0, 0.0, 0.0, tier)

    assert normal == 1.0
    assert target == ceiling


def test_degraded_operation_targets_normal_behaviour_not_the_incident():
    # 5% errors right now, 0.5% normally.
    target, normal = heuristic_availability_target(0.05, 0.005, 0.0, "critical")

    assert normal == 0.995
    assert 0.99 <= target <= normal


def test_without_baseline_current_rate_is_used():
    target, normal = heuristic_availability_target(0.002, None, 0.0, "standard")

    assert normal == 0.998
    assert target <= normal


def test_latency_spike_does_not_set_the_target():
    target_ms, normal = heuristic_latency_target(1200.0, 250.0, 0.0, "critical")

    assert normal == 250.0
    assert target_ms < 400.0


@pytest.mark.parametrize("sdk_tier", ["internal", "experimental", "INTERNAL"])
def test_the_sdks_other_tiers_get_backgrounds_targets_not_standards(sdk_tier):
    """They used to fall through to standard, 10x stricter on availability (#172)."""
    assert get_benchmark_for_tier(sdk_tier) == get_benchmark_for_tier("background")
    assert get_benchmark_for_tier(sdk_tier)["availability_target"] == 0.99
    assert compute_dynamic_headroom(0.01, 0.0, sdk_tier) == compute_dynamic_headroom(0.01, 0.0, "background")
    for slo_type, target in (("availability", 0.99), ("latency", 3000.0)):
        assert compare_target_to_industry(target, slo_type, sdk_tier) == (
            compare_target_to_industry(target, slo_type, "background")
        )


def test_a_tier_nobody_defines_still_gets_standards_targets():
    assert get_benchmark_for_tier("something-else") == get_benchmark_for_tier("standard")
