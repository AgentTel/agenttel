"""What the prompts tell a model about an availability target matches what the agent does with one.

The agent holds a model's availability target to the one that leaves at least half the error budget at
the normal error rate (``sample.baseline_bound``), so the prompts give that rule, and limit headroom to
latency. A downtime is per 30 days, the SLO's window, as a card's nines label gives it.
"""

from __future__ import annotations

import json
import re

import pytest

from agenttel_server.agents.error_budget import prompts as budget_prompts
from agenttel_server.agents.slo import prompts as slo_prompts
from agenttel_server.agents.slo.benchmarks import (
    AVAILABILITY_FLOOR,
    MAX_AVAILABILITY_TARGET,
    half_budget_target,
    nines_label,
)

PROMPTS = {
    "SLO_ANALYSIS_SYSTEM": slo_prompts.SLO_ANALYSIS_SYSTEM,
    "SLO_PROPOSAL_FEW_SHOT": slo_prompts.SLO_PROPOSAL_FEW_SHOT,
    "SLO_BUDGET_ANALYSIS_PROMPT": slo_prompts.SLO_BUDGET_ANALYSIS_PROMPT,
    "ERROR_BUDGET_SYSTEM": budget_prompts.ERROR_BUDGET_SYSTEM,
}


def _example(service: str) -> tuple[str, dict]:
    """A few-shot example's tier, from its input line, and its output."""
    text = slo_prompts.SLO_PROPOSAL_FEW_SHOT.replace("{{", "{").replace("}}", "}")
    [match] = re.finditer(r"Input: service=" + re.escape(service) + r".*?tier=(\w+)\nOutput:\n(\{.*?\n\})", text, re.S)
    return match.group(1), json.loads(match.group(2))


@pytest.mark.parametrize("name", PROMPTS)
def test_no_prompt_gives_a_downtime_a_month(name):
    assert "/month" not in PROMPTS[name]


def test_99_9_gives_43m_12s_per_30_days():
    assert nines_label(0.999) == "3 nines (43m 12s of downtime per 30 days)"
    assert "A 99.9% SLO gives 43m 12s of allowed downtime per 30 days." in slo_prompts.SLO_ANALYSIS_SYSTEM
    assert "(43m 12s per 30 days)" in budget_prompts.ERROR_BUDGET_SYSTEM


@pytest.mark.parametrize("name", ["SLO_ANALYSIS_SYSTEM", "SLO_BUDGET_ANALYSIS_PROMPT"])
def test_the_headroom_step_is_for_latency(name):
    for line in PROMPTS[name].splitlines():
        if "dynamic headroom" in line:
            assert "For latency" in line, line


@pytest.mark.parametrize("service", ["payment-engine", "analytics-pipeline"])
def test_an_availability_example_follows_the_half_budget_rule(service):
    tier, example = _example(service)
    rate = round(1 - example["baseline"], 6)

    assert example["type"] == "availability"
    assert example["target"] == half_budget_target(rate, tier)
    assert "headroom" not in example["reasoning"]
    assert f"{nines_label(example['target']).split('(')[1].split(' of downtime')[0]} per 30 days" in example["reasoning"]


def test_the_path_to_four_nines_is_on_the_half_budget_rule():
    _, example = _example("payment-engine")

    assert example["industry_comparison"].endswith("Path to 99.99% requires reducing error rate to 0.005% or less.")
    assert half_budget_target(0.00005, "critical") == 0.9999


# The proposal review: an availability target is held to the half-budget rule, not to the baseline.
DECISION = " ".join(slo_prompts.SLO_DECISION_PROMPT.split())


def test_the_review_takes_the_agents_own_availability_bounds():
    assert f"Availability: Must be between {AVAILABILITY_FLOOR:.2f} and {MAX_AVAILABILITY_TARGET}" in DECISION
    assert "0.95 and 0.99999" not in DECISION


def test_the_review_holds_an_availability_target_to_half_its_budget():
    assert "should not be looser than the baseline" not in DECISION
    assert (
        "An availability target sits below the baseline by design: it should leave at least half its error "
        "budget at the baseline error rate, so at most 1 - 2 x the rate (a 0.2% error rate gives 99.6%), or be "
        f"{AVAILABILITY_FLOOR:.2f}, the lowest an SLO accepts." in DECISION
    )
    assert half_budget_target(0.002, "standard") == 0.996
    # A target tighter than the rule is still fine as a floor in a degraded or volatile period.
    assert (
        "A target tighter than that is fine only if the reasoning explicitly frames it as a floor / "
        "anti-regression target during a degraded or volatile period" in DECISION
    )


def test_the_review_checks_headroom_on_latency_only():
    [line] = [line for line in slo_prompts.SLO_DECISION_PROMPT.splitlines() if "**Headroom check**" in line]
    assert line.startswith("- **Headroom check** (latency, before any raise):")
    assert "availability" not in line
