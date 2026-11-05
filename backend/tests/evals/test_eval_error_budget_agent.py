"""Error Budget Agent evaluation tests with real LLM calls.

In this agent the budgets decide and the model writes the words. Each service's zone, whether it
needs a deployment freeze and whether its freeze can be lifted come from its SLO budgets; the model
explains them, and the agent keeps its reasoning and deployment recommendation for a service only
where what it says of a freeze or lift agrees (``_budgets_decide``). So these grade what the model
can change, structurally, against budgets measured from seeded traffic:

    the answer parsed, with no fallback to the heuristics ──▶ the eval's guard (conftest.LlmWatch)
    it agrees with the budgets, so its words are kept ─────┐
    the reasoning names the service and its budget left ───┼▶ grading.grade_budget_words
    a freeze, lift or warning carries those words ─────────┘
    zones, freezes and lifts are the budgets', whatever it said ▶ grading.grade_budget_decisions

When every service is green the agent doesn't ask the model, and the eval checks it made no call.

No LLM-as-judge here. Its words can't change a decision, the structural checks above cover what a
person needs from them, and the judge in ``grading.py`` is the agent's own model (see
test_eval_slo_agent.py), so it would add spend and a biased score. A different-model judge can come
in later for both agents.

Run:
    pytest tests/evals/test_eval_error_budget_agent.py -m eval -v

Requires:
    LLM_PROVIDER and LLM_API_KEY environment variables set.
"""

from __future__ import annotations

import pytest

from agenttel_server.agents.error_budget import ErrorBudgetAgent
from tests.evals.conftest import load_scenarios
from tests.evals.grading import grade_budget_decisions, grade_budget_words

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
async def test_error_budget_words_and_decisions(scenario, seed_budget_scenario, budget_answers, fail_if_llm_failed, setup_storage):
    """The budgets decide, and the model's words for each service it's shown are its own and kept."""
    await seed_budget_scenario(scenario)

    analysis, actions = await run_budget_agent()

    grade_budget_decisions(scenario, analysis, actions)
    grade_budget_words(scenario, analysis, actions, budget_answers, fail_if_llm_failed.calls)
