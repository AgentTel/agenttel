"""SLO Agent evaluation tests with real LLM calls and quality grading.

These tests verify that the SLO Agent makes good decisions, not just that the
integration works.  They run against a real LLM provider and grade both structural
correctness (deterministic assertions) and reasoning quality: a judge reads each of the
scenario's qualitative criteria as its own dimension (``grading.slo_dimensions``,
``judges.ModelJudge``), answering pass, fail or unknown with a reason. A case passes
when ``SLO_JUDGE_THRESHOLD`` of its dimensions pass; unknown is never a pass, and a case
that misses the threshold only for its unknowns is recorded as unknown, not failed.

Caveat: the judge uses the same provider/model as the agent under test. This biases
scores: a green run prevents prompt-shape regressions but is a weak signal of reasoning
quality. Swap to a stronger, different-family judge, and calibrate it against people's
labels (``judges.py``), before treating scores as a quality claim.

Run (``EVAL_TRIALS=3`` runs each case three times, for pass@k and pass^k):
    pytest tests/evals/test_eval_slo_agent.py -m eval -v

Requires:
    LLM_PROVIDER and LLM_API_KEY environment variables set.
"""

from __future__ import annotations

import pytest

from agenttel_server.agents.slo import SloAgent
from tests.evals.conftest import load_scenarios
from tests.evals.grading import SLO_JUDGE_THRESHOLD, grade_structure, slo_dimensions, slo_judge_case
from tests.evals.judges import ModelJudge, assert_judgement, judge_all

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
async def test_slo_proposal_quality(scenario, seed_scenario, setup_storage, fail_if_llm_failed, eval_verdicts):
    """Agent should propose SLOs that meet structural and qualitative criteria."""
    await seed_scenario(scenario)

    agent = SloAgent()
    obs = await agent.observe()
    analysis = await agent.reason(obs)
    actions = await agent.decide(analysis)

    proposals = _extract_proposals(actions)

    grade_structure(scenario, proposals)
    fail_if_llm_failed.agent_done()  # the judge's calls after this are its own

    # --- Qualitative grading: one judge call per criterion ---

    dimensions = slo_dimensions(scenario)
    if dimensions:
        eval_verdicts.extend(await judge_all(ModelJudge(), dimensions, slo_judge_case(scenario, analysis, proposals)))
        assert_judgement(scenario["id"], eval_verdicts, SLO_JUDGE_THRESHOLD)
