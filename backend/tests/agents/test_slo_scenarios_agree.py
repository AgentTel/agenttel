"""The SLO eval scenarios agree with the rules the agent keeps, checked offline with no model.

An availability target that rests on a baseline error rate is at most the agent's own target, the
highest on its steps that leaves half the error budget at that rate (``sample.baseline_bound``): the
agent lowers a model's that is higher. So a scenario's range has to hold that target, and a case that
says its target can't pass a ceiling has a range no higher than the availability its baseline
achieves, and words that name the rate the target rests on. volatile_sparse used to say 2.5% / 97.5%
while its seed's 3% baseline, and so 97%, is what holds the target, so a judge reading it literally
failed a reply that followed the agent's rules.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from agenttel_server.agents.slo.sample import baseline_bound, held_to_the_baseline

# Read here, not through tests/evals/conftest.py, whose autouse fixture needs an LLM key
# (as tests/agents/test_slo_heuristic_targets.py does).
_DIR = Path(__file__).parents[1] / "evals" / "scenarios"
_SCENARIOS = [
    scenario for name in ("slo_proposals.yaml", "slo_proposals_plain_otel.yaml")
    for scenario in yaml.safe_load((_DIR / name).read_text())["scenarios"]
]

_ON_A_BASELINE = [
    pytest.param(scenario, {**operation["metrics"], "tier": service.get("tier", "standard")},
                 id=f"{scenario['id']}:{operation['name']}")
    for scenario in _SCENARIOS
    if scenario.get("expected", {}).get("availability_target")
    for service in scenario["seed"].get("services", [])
    for operation in service.get("operations", [])
    if operation.get("metrics", {}).get("baseline_error_rate") is not None
]


@pytest.mark.parametrize(("scenario", "entry"), _ON_A_BASELINE)
def test_each_range_holds_the_target_the_agent_holds_a_model_to(scenario, entry):
    bounds = scenario["expected"]["availability_target"]
    assert bounds["min"] <= round(baseline_bound(entry) * 100, 2) <= bounds["max"]


def _volatile_sparse() -> tuple[dict, dict]:
    scenario = next(s for s in _SCENARIOS if s["id"] == "volatile_sparse")
    service = scenario["seed"]["services"][0]
    return scenario, {**service["operations"][0]["metrics"], "tier": service["tier"]}


def test_volatile_sparse_never_allows_a_target_over_what_its_baseline_achieves():
    scenario, entry = _volatile_sparse()
    achieved = round((1 - max(entry["baseline_error_rate"], entry["error_rate"])) * 100, 2)
    assert achieved == 97.0
    assert scenario["expected"]["availability_target"]["max"] <= achieved


def test_volatile_sparse_names_the_rate_its_target_rests_on():
    scenario, entry = _volatile_sparse()
    assert entry["baseline_error_rate"] == 0.03
    first = scenario["grading"]["qualitative"][0]
    for words in (scenario["description"], first):
        assert "3%" in words, words
    assert "~97%" in scenario["description"]
    # The current window looks better than the baseline only in this case: anchoring on it is the
    # reasoning the case is there to catch, so the criterion must not accept it.
    assert "not from the 2.5%" in first, first


def test_a_reply_anchored_on_the_current_window_is_held_to_the_baseline():
    """A model that set 95% from the 2.5% window has its target lowered to the 3% baseline's 94%,
    and its sentence about 95% dropped, so only a target from the baseline reaches the judge."""
    _, entry = _volatile_sparse()
    proposal = {
        "service": "experimental-api", "operation": "POST /api/experiment", "type": "availability",
        "target": 0.95, "baseline": 0.975, "confidence": 0.6,
        "reasoning": "The observed 2.50% error rate caps availability at 97.50%. "
                     "Leaving half the budget gives 1 - 2 x 2.50% = 95.00%. Throughput is only 15 RPM.",
    }
    held = held_to_the_baseline(proposal, entry)
    assert held is not None
    assert held["target"] == 0.94
    assert "95.00%" not in held["reasoning"]
    assert "15 RPM" in held["reasoning"]
