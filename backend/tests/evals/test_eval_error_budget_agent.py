"""Error Budget Agent evaluation tests with real LLM calls.

In this agent the budgets decide and the model writes the words. Each service's zone, whether it
needs a deployment freeze and whether its freeze can be lifted come from its SLO budgets; the model
explains them, and the agent keeps its reasoning and deployment recommendation for a service only
where what it says of a freeze or lift doesn't argue (``_budgets_decide``). So these grade what the
model can change, structurally, against budgets measured from seeded traffic:

    the answer parsed, with no fallback to the heuristics ──▶ the eval's guard (conftest.LlmWatch)
    it states the freeze and lift as the budgets did, ─────┐
      so its words are kept                                │
    the reasoning opens as the service's notices do: ──────┤
      its name, its budget left as the screens show it,    │
      the deploy advice of its zone                        ├▶ grading.grade_budget_words
    no word a person reads names a zone's colour ──────────┤
    a freeze, lift or warning carries those words ─────────┘
    zones, freezes and lifts are the budgets', whatever it said ▶ grading.grade_budget_decisions

When every service is green the agent doesn't ask the model, and the eval checks it made no call.

What the prose argues, code can't check. An answer whose freeze and lift agree with the budgets but
whose words argue for the other decision ("no freeze is needed, keep deploying" on a freeze request, or
"lift it now" on a freeze held for a person) passes those checks, and the agent puts those words on the
request. So a judge then reads each service's words on two dimensions (``grading.budget_dimensions``),
each its own call answering pass, fail or unknown with a reason:

    agrees with the decision            the words don't argue against the decision they explain
    no deploy blamed without evidence   where nothing seeded shows a deploy, the words don't say or
                                        imply one caused the burn

Every dimension must pass. Unknown, the judge couldn't tell, is never a pass: a case held back only by
unknowns is recorded as unknown, not failed (``judges.judgement``). The judge is the agent's own model
(see test_eval_slo_agent.py), which biases it; a judge on a different model, calibrated against
people's labels (``judges.py``), is a decision still to make.

Run (``EVAL_TRIALS=3`` runs each case three times, for pass@k and pass^k):
    pytest tests/evals/test_eval_error_budget_agent.py -m eval -v

Requires:
    LLM_PROVIDER and LLM_API_KEY environment variables set.
"""

from __future__ import annotations

import pytest

from agenttel_server.agents.error_budget import ErrorBudgetAgent
from tests.evals.conftest import load_scenarios
from tests.evals.grading import (
    BUDGET_JUDGE_THRESHOLD,
    budget_dimensions,
    budget_judge_cases,
    grade_budget_decisions,
    grade_budget_words,
)
from tests.evals.judges import ModelJudge, assert_judgement, judge_all

# Spans written straight to the store, then plain OpenTelemetry through the OTLP receiver.
SCENARIOS = load_scenarios("error_budget.yaml") + load_scenarios("error_budget_plain_otel.yaml")


async def run_budget_agent() -> tuple[dict, list]:
    """The analysis, and what the agent decides on it the second time: one observe and reason, then
    decide twice, as over two cycles with the budgets unchanged. A freeze request or a warning waits
    for the second (its sustained cycles); a lift doesn't wait."""
    agent = ErrorBudgetAgent()
    analysis = await agent.reason(await agent.observe())
    await agent.decide(analysis)
    return analysis, await agent.decide(analysis)


@pytest.mark.eval
@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s["id"])
async def test_error_budget_words_and_decisions(
    scenario, seed_budget_scenario, budget_answers, fail_if_llm_failed, eval_verdicts, setup_storage,
):
    """The budgets decide, and the model's words for each service it's shown are its own and kept, and
    neither argue against the decision nor blame a deploy nothing shows."""
    await seed_budget_scenario(scenario)

    analysis, actions = await run_budget_agent()

    grade_budget_decisions(scenario, analysis, actions)
    grade_budget_words(scenario, analysis, actions, budget_answers, fail_if_llm_failed.calls)
    fail_if_llm_failed.agent_done()  # the judge's calls after this are its own

    judge = ModelJudge()
    for service, case in budget_judge_cases(scenario, budget_answers[-1] if budget_answers else None):
        eval_verdicts.extend(await judge_all(judge, budget_dimensions(scenario, service), case, subject=service))
    assert_judgement(scenario["id"], eval_verdicts, BUDGET_JUDGE_THRESHOLD)
