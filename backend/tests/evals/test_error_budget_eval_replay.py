"""The Error Budget eval, replayed offline: every scenario, with the eval's own seeding, run, guard
and grading, and a scripted model behind the real resilient provider in place of a real one.

The scripted model answers each service it's shown in one of these modes:

    agrees with the budgets' decisions, giving ──┐ the agent keeps its words, and the eval passes:
    the share left or the share spent ───────────┘ decisions and words
    says nothing of a freeze or a lift ──────────▶ the agent keeps its words, and the eval's words
                                                   check fails the case: the prompt asks for both,
                                                   and nothing shows the words agree
    agrees, but gives a wrong figure, the share ─▶ the agent keeps its words, and the eval's words
    spent as the share left, or another            check fails the case
    service's name
    argues against them ─────────────────────────▶ the agent drops its words for its heuristics',
                                                   the decisions stay the budgets', and the eval's
                                                   words check fails the case
    JSON cut off part way ───────────────────────▶ the agent falls back to its heuristics, and the
                                                   eval's guard fails the case

Whatever it says, the zones, freezes and lifts are the budgets'. When every service is green the
agent doesn't ask it, in any mode.

After the replay, the words check on answers built by hand: which figures it reads as the budget
left, agreeing words that the agent didn't keep or that a freeze request doesn't carry, and the
example answer in the agent's own prompt, which it passes.
"""

from __future__ import annotations

import json

import pytest

from agenttel_server.agents.error_budget.prompts import BUDGET_ANALYSIS_PROMPT
from agenttel_server.agents.schemas import ErrorBudgetReasonResponse, ErrorBudgetServiceAssessment
from agenttel_server.config import settings
from agenttel_server.models.agent import AgentAction
from agenttel_server.platform.llm import base as llm_base
from agenttel_server.platform.llm.base import LLMProvider, LLMResponse
from agenttel_server.platform.llm.resilience import ResilientLLMProvider
from tests.evals.conftest import LlmWatch
from tests.evals.grading import BUDGET_DECISIONS, grade_budget_decisions, grade_budget_words
from tests.evals.test_eval_error_budget_agent import SCENARIOS, run_budget_agent

# In everything the scripted model writes: words that have it are the model's, not the heuristics'.
_MODEL_SAID = "The scripted model wrote this."

# How the scripted model answers, and what the eval's words check fails an answer for: None where it
# passes. A cut-off answer is the guard's to fail.
MODES = {
    "agrees": None,
    "agrees, giving the share spent": None,
    "says nothing of the decision": "doesn't state needs_freeze",
    "gives a wrong figure": "doesn't give .*'s budget left",
    "gives the share spent as left": "doesn't give .*'s budget left",
    "names another service": "doesn't name",
    "argues against it": "argue against the budgets",
    "cut off": None,
}


class ScriptedModel(LLMProvider):
    """Answers the Error Budget agent's question for each service in its ``budget_decisions``, in
    ``mode``. Its reasoning names the service and the budget it has left, as the eval asks of a real
    model, unless the mode gets one of them wrong."""

    def __init__(self) -> None:
        self.mode = "agrees"

    async def complete(self, system_prompt, user_message, max_tokens=2048, temperature=0.3, json_mode=False):
        raise AssertionError("the Error Budget agent asks through analyze()")

    async def analyze(self, system_prompt, data, question, max_tokens=2048):
        if question != BUDGET_ANALYSIS_PROMPT:
            raise AssertionError(f"not a question the Error Budget agent asks: {question[:60]}")
        left = {str(s["service"]): float(s["min_budget_remaining"]) for s in data["service_summaries"]}
        assessments = []
        for service, decided in data["budget_decisions"].items():
            flags = {key: bool(decided[key]) for key in ("needs_freeze", "can_lift_freeze")}
            if self.mode == "argues against it":
                flags = {key: not value for key, value in flags.items()}
            assessments.append({
                "service": service,
                **({} if self.mode == "says nothing of the decision" else flags),
                "deployment_recommendation": f"Follow the {decided['zone']} zone's policy. {_MODEL_SAID}",
                "reasoning": f"{self._budget_left(service, left[service])}, in the {decided['zone']} zone. {_MODEL_SAID}",
            })
        text = json.dumps({
            "service_assessments": assessments, "reallocation_recommendations": [],
            "overall_summary": f"{len(assessments)} service(s) need attention. {_MODEL_SAID}",
        })
        if self.mode == "cut off":
            text = text[: len(text) // 2]
        return LLMResponse(content=text, model="scripted", usage={"input_tokens": 1, "output_tokens": 1})

    def _budget_left(self, service: str, left: float) -> str:
        """What the reasoning says of the service and the budget it has left (``left``, a fraction)."""
        named = "another-service" if self.mode == "names another service" else service
        if self.mode == "agrees, giving the share spent":
            return f"{named} has spent {1 - left:.1%} of its error budget"
        figure = {"gives a wrong figure": left + 0.1, "gives the share spent as left": 1 - left}.get(self.mode, left)
        return f"{named} has {figure:.1%} of its error budget left"


@pytest.fixture
def scripted_model(monkeypatch) -> ScriptedModel:
    """The scripted model as the configured provider, behind the resilient wrapper agents get."""
    model = ScriptedModel()
    monkeypatch.setattr(settings, "llm_api_key", "scripted-not-a-key")
    monkeypatch.setattr(llm_base, "_provider", ResilientLLMProvider(model))
    return model


@pytest.fixture(autouse=True)
def fail_if_llm_failed(scripted_model):
    """The eval's own guard, on the scripted model: it needs a provider before it starts. The test
    checks it, so that a case can expect it to fail."""
    with LlmWatch() as watch:
        yield watch


def _words_on_record(scenario: dict, analysis: dict, actions: list) -> list[str]:
    """The words a person reads for each service the model is shown: its assessment's reasoning and
    recommendation, and the reasoning on what's decided for it."""
    shown = {service for service, want in scenario["expected"]["services"].items() if want["zone"] != "green"}
    words = [
        str(a[key]) for a in analysis["service_assessments"] if a["service"] in shown
        for key in ("reasoning", "deployment_recommendation")
    ]
    return words + [
        str(a.params.get("reasoning")) for a in actions
        if a.action_type in BUDGET_DECISIONS and a.params.get("service") in shown
    ]


@pytest.mark.parametrize("mode", list(MODES))
@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s["id"])
async def test_the_budgets_decide_and_the_eval_grades_the_models_words(
    scenario, mode, scripted_model, fail_if_llm_failed, budget_answers, seed_budget_scenario, setup_storage,
):
    scripted_model.mode = mode
    await seed_budget_scenario(scenario)

    analysis, actions = await run_budget_agent()

    grade_budget_decisions(scenario, analysis, actions)  # whatever the model said
    words = _words_on_record(scenario, analysis, actions)
    if scenario["expected"]["model_calls"] == 0:  # not asked, in any mode
        grade_budget_words(scenario, analysis, actions, budget_answers, fail_if_llm_failed.calls)
        fail_if_llm_failed.check()
        assert not words
        return
    if mode == "cut off":
        assert not any(_MODEL_SAID in w for w in words), "no word of an answer that didn't parse reaches a person"
        assert budget_answers == [None]
        with pytest.raises(pytest.fail.Exception, match="answer didn't parse"):
            fail_if_llm_failed.check()
        return

    fail_if_llm_failed.check()  # it parsed: the words check is what grades it
    if mode == "argues against it":
        assert not any(_MODEL_SAID in w for w in words), "no word of an answer that argues reaches a person"
    else:
        assert words and all(_MODEL_SAID in w for w in words), "the agent keeps the words of an answer that doesn't argue"
    if MODES[mode] is None:
        grade_budget_words(scenario, analysis, actions, budget_answers, fail_if_llm_failed.calls)
    else:
        with pytest.raises(AssertionError, match=MODES[mode]):
            grade_budget_words(scenario, analysis, actions, budget_answers, fail_if_llm_failed.calls)


# ---------------------------------------------------------------------------
# The words check on answers built by hand
# ---------------------------------------------------------------------------

_RED = next(s for s in SCENARIOS if s["id"] == "fast_burn_red")  # checkout-api: 5% left, a freeze requested
_SAID = "checkout-api has 5% of its error budget left, in the red zone."
_RECOMMENDED = "Freeze deploys until the budget recovers."
_HEURISTICS_SAID = "Error budget critically low."


def _grade_red(
    reasoning: str = _SAID, *, kept_reasoning: str | None = None, kept_recommendation: str = _RECOMMENDED,
    carried: str | None = None,
) -> None:
    """``grade_budget_words`` on fast_burn_red, for an answer that agrees with the budgets and gives
    ``reasoning``: the agent kept ``kept_reasoning`` and ``kept_recommendation``, and its freeze request
    carries ``carried`` (``reasoning`` where not given), as a scenario's run would leave them."""
    answer = ErrorBudgetReasonResponse(service_assessments=[ErrorBudgetServiceAssessment(
        service="checkout-api", needs_freeze=True, can_lift_freeze=False,
        deployment_recommendation=_RECOMMENDED, reasoning=reasoning,
    )])
    analysis = {"service_assessments": [{
        "service": "checkout-api", "reasoning": reasoning if kept_reasoning is None else kept_reasoning,
        "deployment_recommendation": kept_recommendation,
    }]}
    freeze = AgentAction(
        id="freeze", agent_id="error-budget-agent", tenant_id="test", action_type="enforce_deployment_freeze",
        description="Deployment freeze", params={"service": "checkout-api", "reasoning": reasoning if carried is None else carried},
    )
    grade_budget_words(_RED, analysis, [freeze], [answer], 1)


@pytest.mark.parametrize(("reasoning", "gives_it"), [
    ("checkout-api has 5% of its error budget left.", True),
    ("checkout-api has 5.0 percent of its error budget remaining.", True),
    ("The remaining error budget for checkout-api is 5%.", True),
    ("checkout-api has consumed 95% of its error budget.", True),
    ("95% of checkout-api's error budget has been spent, leaving 5%.", True),
    ("checkout-api failed 45.6% of the last hour's requests, so 5% of its error budget is left.", True),
    ("checkout-api still has 95% of its error budget remaining.", False),  # backwards
    ("checkout-api has spent only 5% of its error budget.", False),  # backwards
    ("checkout-api has 50% of its error budget left.", False),
    ("checkout-api has 0.05 of its error budget left.", False),  # not a percentage
    ("checkout-api failed 45.6% of the last hour's requests.", False),  # not a budget
])
def test_the_words_check_reads_a_figure_as_its_word_says(reasoning, gives_it):
    if gives_it:
        _grade_red(reasoning)
    else:
        with pytest.raises(AssertionError, match="doesn't give checkout-api's budget left, 5%"):
            _grade_red(reasoning)


def test_the_words_check_passes_agreeing_words_the_agent_kept():
    _grade_red()


def test_the_prompts_own_example_passes_the_words_check():
    """The answer the agent's prompt shows a model is one the eval passes: it states the freeze and
    lift, and its reasoning names the service and gives the 15% its budget has left."""
    assert "payment-service, whose `opening` in budget_decisions is \"payment-service's budget is down to 15.0% left" in BUDGET_ANALYSIS_PROMPT
    example = ErrorBudgetServiceAssessment.model_validate_json(BUDGET_ANALYSIS_PROMPT.split("Expected assessment:", 1)[1].strip())
    scenario = {"id": "the prompt's example", "expected": {"model_calls": 1, "services": {example.service: {
        "zone": "orange", "budget_left": 0.15, "needs_freeze": False, "can_lift_freeze": False,
    }}}}
    analysis = {"service_assessments": [{
        "service": example.service, "reasoning": example.reasoning, "deployment_recommendation": example.deployment_recommendation,
    }]}
    grade_budget_words(scenario, analysis, [], [ErrorBudgetReasonResponse(service_assessments=[example])], 1)


@pytest.mark.parametrize(("lost", "fails_with"), [
    ({"kept_reasoning": _HEURISTICS_SAID}, "didn't keep the model's reasoning"),
    ({"kept_recommendation": _HEURISTICS_SAID}, "didn't keep the model's deployment recommendation"),
    ({"carried": _HEURISTICS_SAID}, "enforce_deployment_freeze for checkout-api doesn't carry the model's reasoning"),
])
def test_the_words_check_fails_agreeing_words_the_agent_didnt_keep(lost, fails_with):
    with pytest.raises(AssertionError, match=fails_with):
        _grade_red(**lost)
