"""The Error Budget eval, replayed offline: every scenario, with the eval's own seeding, run, guard
and grading, and a scripted model behind the real resilient provider in place of a real one.

The scripted model answers each service it's shown in one of four ways:

    agrees with the budgets' decisions ──────┐ the agent keeps its words, and the eval
    says nothing of a freeze or a lift ──────┘ passes: decisions and words
    argues against them ─────────────────────▶ the agent drops its words for its heuristics', the
                                               decisions stay the budgets', and the eval's words
                                               check fails the case
    JSON cut off part way ───────────────────▶ the agent falls back to its heuristics, and the
                                               eval's guard fails the case

Whatever it says, the zones, freezes and lifts are the budgets'. When every service is green the
agent doesn't ask it, in any of the four.
"""

from __future__ import annotations

import json

import pytest

from agenttel_server.agents.error_budget.prompts import BUDGET_ANALYSIS_PROMPT
from agenttel_server.config import settings
from agenttel_server.platform.llm import base as llm_base
from agenttel_server.platform.llm.base import LLMProvider, LLMResponse
from agenttel_server.platform.llm.resilience import ResilientLLMProvider
from tests.evals.conftest import LlmWatch
from tests.evals.grading import BUDGET_DECISIONS, grade_budget_decisions, grade_budget_words
from tests.evals.test_eval_error_budget_agent import SCENARIOS, run_budget_agent

# In everything the scripted model writes: words that have it are the model's, not the heuristics'.
_MODEL_SAID = "The scripted model wrote this."

MODES = ("agrees", "says nothing of the decision", "argues against it", "cut off")
_KEPT = {"agrees", "says nothing of the decision"}


class ScriptedModel(LLMProvider):
    """Answers the Error Budget agent's question for each service in its ``budget_decisions``, in
    ``mode``. Its reasoning names the service and the budget it has left, as the eval asks of a real
    model."""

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
                "reasoning": f"{service} has {left[service]:.1%} of its error budget left, in the {decided['zone']} zone. {_MODEL_SAID}",
            })
        text = json.dumps({
            "service_assessments": assessments, "reallocation_recommendations": [],
            "overall_summary": f"{len(assessments)} service(s) need attention. {_MODEL_SAID}",
        })
        if self.mode == "cut off":
            text = text[: len(text) // 2]
        return LLMResponse(content=text, model="scripted", usage={"input_tokens": 1, "output_tokens": 1})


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


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s["id"])
async def test_the_budgets_decide_and_the_eval_grades_the_models_words(
    scenario, mode, scripted_model, fail_if_llm_failed, budget_answers, seed_budget_scenario, setup_storage,
):
    scripted_model.mode = mode
    await seed_budget_scenario(scenario)

    analysis, actions = await run_budget_agent()

    grade_budget_decisions(scenario, analysis, actions)  # whatever the model said
    if scenario["expected"]["model_calls"] == 0 or mode in _KEPT:
        grade_budget_words(scenario, analysis, actions, budget_answers, fail_if_llm_failed.calls)
        fail_if_llm_failed.check()
        if scenario["expected"]["model_calls"]:
            assert all(_MODEL_SAID in words for words in _words_on_record(scenario, analysis, actions))
        return

    assert not any(_MODEL_SAID in words for words in _words_on_record(scenario, analysis, actions)), (
        "no word of an answer that argues, or that didn't parse, reaches a person"
    )
    if mode == "argues against it":
        with pytest.raises(AssertionError, match="argue against the budgets"):
            grade_budget_words(scenario, analysis, actions, budget_answers, fail_if_llm_failed.calls)
        fail_if_llm_failed.check()  # it parsed: the words check is what fails the case
    else:
        assert budget_answers == [None]
        with pytest.raises(pytest.fail.Exception, match="answer didn't parse"):
            fail_if_llm_failed.check()
