"""SLO Agent evaluation tests with real LLM calls and quality grading.

These tests verify that the SLO Agent makes good decisions, not just that the
integration works.  They run against a real LLM provider and grade both structural
correctness (deterministic assertions) and reasoning quality (LLM-as-judge).

Caveat: the LLM-as-judge in ``grading.py`` currently
uses the same provider/model as the agent under test (single ``get_provider()``
configured via ``LLM_PROVIDER``/``LLM_MODEL``). This biases scores: a green
run prevents prompt-shape regressions but is a weak signal of reasoning quality.
Swap to a stronger, different-family judge (e.g. Claude Sonnet when the agent
is gemma) before treating scores as a quality claim.

Run:
    pytest tests/evals/test_eval_slo_agent.py -m eval -v

Requires:
    LLM_PROVIDER and LLM_API_KEY environment variables set.
"""

from __future__ import annotations

import pytest

from app.agents.slo import SloAgent
from tests.evals.conftest import load_scenarios
from tests.evals.grading import llm_judge

SCENARIOS = load_scenarios("slo_proposals.yaml")

_PROPOSAL_SCENARIOS = [s for s in SCENARIOS if s["expected"].get("proposes_slo", True)]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _extract_proposals(actions: list) -> list:
    """Filter actions to only SLO proposals."""
    return [a for a in actions if a.action_type == "propose_slo"]


# ---------------------------------------------------------------------------
# Tests: scenarios where agent SHOULD propose
# ---------------------------------------------------------------------------


@pytest.mark.eval
@pytest.mark.parametrize("scenario", _PROPOSAL_SCENARIOS, ids=lambda s: s["id"])
async def test_slo_proposal_quality(scenario, seed_scenario, setup_storage):
    """Agent should propose SLOs that meet structural and qualitative criteria."""
    await seed_scenario(scenario)
    expected = scenario["expected"]

    agent = SloAgent()
    obs = await agent.observe()
    analysis = await agent.reason(obs)
    actions = await agent.decide(analysis)

    proposals = _extract_proposals(actions)

    # --- Structural grading ---

    min_proposals = expected.get("min_proposals", 1)
    assert len(proposals) >= min_proposals, (
        f"[{scenario['id']}] Expected at least {min_proposals} proposal(s), "
        f"got {len(proposals)}"
    )

    # Check availability target range if specified
    if "availability_target" in expected:
        bounds = expected["availability_target"]
        # Find the availability proposal
        avail_proposals = [
            p for p in proposals
            if p.params.get("slo_type") == "availability"
        ]
        assert len(avail_proposals) >= 1, (
            f"[{scenario['id']}] Expected an availability proposal"
        )
        target = float(avail_proposals[0].params["target"])
        # Normalise: target may be 0.999 or 99.9
        target_pct = target * 100 if target < 1 else target
        assert bounds["min"] <= target_pct <= bounds["max"], (
            f"[{scenario['id']}] Availability target {target_pct}% "
            f"outside [{bounds['min']}, {bounds['max']}]"
        )

    # Check latency target range if specified
    if "latency_target_p99_ms" in expected:
        bounds = expected["latency_target_p99_ms"]
        lat_proposals = [
            p for p in proposals
            if p.params.get("slo_type") == "latency"
        ]
        if lat_proposals:
            target_ms = float(lat_proposals[0].params["target"])
            assert bounds["min"] <= target_ms <= bounds["max"], (
                f"[{scenario['id']}] Latency target {target_ms}ms "
                f"outside [{bounds['min']}, {bounds['max']}]"
            )

    # Check confidence if specified
    if "confidence" in expected:
        conf_bounds = expected["confidence"]
        for p in proposals:
            confidence = float(p.params.get("confidence", 0))
            if "min" in conf_bounds:
                assert confidence >= conf_bounds["min"], (
                    f"[{scenario['id']}] Confidence {confidence} "
                    f"below minimum {conf_bounds['min']}"
                )
            if "max" in conf_bounds:
                assert confidence <= conf_bounds["max"], (
                    f"[{scenario['id']}] Confidence {confidence} "
                    f"above maximum {conf_bounds['max']}"
                )

    # --- Qualitative grading (LLM-as-judge) ---

    qualitative_criteria = scenario.get("grading", {}).get("qualitative", [])
    if qualitative_criteria:
        result = await llm_judge(
            scenario_description=scenario["description"],
            agent_input=scenario["seed"],
            agent_output={
                "analysis": analysis,
                "proposals": [
                    {
                        "action_type": p.action_type,
                        "params": p.params,
                        "description": p.description,
                    }
                    for p in proposals
                ],
            },
            criteria=qualitative_criteria,
        )
        assert result["overall"] >= 0.7, (
            f"[{scenario['id']}] Qualitative score {result['overall']:.2f} "
            f"below 0.7 threshold. Reasoning: {result['reasoning']}"
        )
