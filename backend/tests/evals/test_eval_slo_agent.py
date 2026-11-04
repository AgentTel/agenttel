"""SLO Agent evaluation tests with real LLM calls and quality grading.

These tests verify that the SLO Agent makes good decisions, not just that the
integration works.  They run against a real LLM provider and grade both structural
correctness (deterministic assertions) and reasoning quality (LLM-as-judge).

Caveat: the LLM-as-judge in ``grading.py`` currently
uses the same provider/model as the agent under test. This biases scores: a green
run prevents prompt-shape regressions but is a weak signal of reasoning quality.
Swap to a stronger, different-family judge before treating scores as a quality claim.

Run:
    pytest tests/evals/test_eval_slo_agent.py -m eval -v

Requires:
    LLM_PROVIDER and LLM_API_KEY environment variables set.
"""

from __future__ import annotations

import pytest

from agenttel_server.agents.slo import SloAgent
from tests.evals.conftest import load_scenarios
from tests.evals.grading import grade_structure, llm_judge

# SDK-attribute scenarios, then plain OpenTelemetry ones (server-computed metrics only).
SCENARIOS = load_scenarios("slo_proposals.yaml") + load_scenarios("slo_proposals_plain_otel.yaml")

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

    agent = SloAgent()
    obs = await agent.observe()
    analysis = await agent.reason(obs)
    actions = await agent.decide(analysis)

    proposals = _extract_proposals(actions)

    grade_structure(scenario, proposals)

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
