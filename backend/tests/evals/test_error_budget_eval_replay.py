"""The Error Budget eval, replayed offline: every scenario, with the eval's own seeding, run, guard
and grading, and a scripted model behind the real resilient provider in place of a real one.

The scripted model answers each service it's shown in one of these modes, its reasoning opening with
the words the agent gave it (``budget_decisions``' ``opening``) unless the mode gets part of them wrong:

    agrees with the budgets' decisions ──────────▶ the agent keeps its words, and the eval passes:
                                                   decisions and words
    says nothing of a freeze or a lift ──────────▶ the agent keeps its words, and the eval's words
                                                   check fails the case: the prompt asks for both,
                                                   and nothing shows the words agree
    agrees, but opens with a wrong figure, the ──▶ the agent keeps its words, and the eval's words
    budget to a whole percent, the share spent     check fails the case
    as left, another service's name, another
    zone's advice, or a lift's told to hold
    deploys; or names the zone's colour
    argues against them ─────────────────────────▶ the agent drops its words for its heuristics',
                                                   the decisions stay the budgets', and the eval's
                                                   words check fails the case
    JSON cut off part way ───────────────────────▶ the agent falls back to its heuristics, and the
                                                   eval's guard fails the case

Whatever it says, the zones, freezes and lifts are the budgets'. When every service is green the
agent doesn't ask it, in any mode. A lift told to hold deploys is a mode only where the budgets lift a
freeze: elsewhere it agrees.

After the replay, the words check on answers built by hand: how it reads the budget left and the
deploy advice (a frozen service's, a lift's, one back in green), a zone's colour wherever a person reads
it, agreeing words that the agent didn't keep or that a freeze request doesn't carry, a lift the agent
asks a person about, which carries its own words and passes, and the example answer in the agent's own
prompt, which it passes.
"""

from __future__ import annotations

import json
import re

import pytest

from agenttel_server.agents.error_budget.agent import ErrorBudgetAgent
from agenttel_server.agents.error_budget.prompts import BUDGET_ANALYSIS_PROMPT
from agenttel_server.agents.error_budget.service_budgets import SetChange
from agenttel_server.agents.schemas import (
    ErrorBudgetReallocation,
    ErrorBudgetReasonResponse,
    ErrorBudgetServiceAssessment,
)
from agenttel_server.config import settings
from agenttel_server.models.agent import AgentAction
from agenttel_server.platform.llm import base as llm_base
from agenttel_server.platform.llm.base import LLMProvider, LLMResponse
from agenttel_server.platform.llm.resilience import ResilientLLMProvider
from agenttel_server.platform.slo.windows import format_budget_left
from tests.evals.conftest import LlmWatch
from tests.evals.grading import BUDGET_DECISIONS, grade_budget_decisions, grade_budget_words
from tests.evals.test_eval_error_budget_agent import SCENARIOS, run_budget_agent

# In everything the scripted model writes: words that have it are the model's, not the heuristics'.
_MODEL_SAID = "The scripted model wrote this."

# How the scripted model answers, and what the eval's words check fails an answer for: None where it
# passes. A cut-off answer is the guard's to fail.
MODES = {
    "agrees": None,
    "says nothing of the decision": "doesn't state needs_freeze",
    "gives a wrong figure": "doesn't give .*'s budget left",
    "gives the budget to a whole percent": "doesn't give .*'s budget left",
    "gives the share spent as left": "doesn't give .*'s budget left",
    "names another service": "doesn't name",
    "gives another zone's advice": "doesn't give .*'s deploy advice",
    "tells a lift to hold deploys": "doesn't give .*'s deploy advice",
    "names the zone's colour": "name a zone by its colour",
    "argues against it": "argue against the budgets",
    "cut off": None,
}

# The words the agent gives a service's reasoning to open with (handlers.reasoning_opening).
_OPENING = re.compile(
    r"(?P<service>.+)'s budget is (?P<verb>down|back) to (?P<left>\S+) left(?P<measured> \(measured over [^)]+\))?"
    r"(?:: (?P<advice>[^.]+))?\."
)


class ScriptedModel(LLMProvider):
    """Answers the Error Budget agent's question for each service in its ``budget_decisions``, in
    ``mode``. Its reasoning opens with the words the agent gave it for the service, as the eval asks of
    a real model, unless the mode gets part of them wrong."""

    def __init__(self) -> None:
        self.mode = "agrees"
        self.openings: list[str] = []  # the agent's, as it gave them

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
                "deployment_recommendation": f"Look into what's failing first. {_MODEL_SAID}",
                "reasoning": f"{self._opening(decided, left[service])} {_MODEL_SAID}",
            })
        text = json.dumps({
            "service_assessments": assessments, "reallocation_recommendations": [],
            "overall_summary": f"{len(assessments)} service(s) need attention. {_MODEL_SAID}",
        })
        if self.mode == "cut off":
            text = text[: len(text) // 2]
        return LLMResponse(content=text, model="scripted", usage={"input_tokens": 1, "output_tokens": 1})

    def _opening(self, decided: dict, left: float) -> str:
        """What the reasoning opens with: the agent's ``opening`` for the service, with the part the mode
        gets wrong (``left``: the budget left, a fraction)."""
        self.openings.append(decided["opening"])
        given = _OPENING.fullmatch(decided["opening"])
        assert given, f"not an opening the agent gives: {decided['opening']!r}"
        service, verb, figure, advice = given["service"], given["verb"], given["left"], given["advice"]
        measured = given["measured"] or ""
        if self.mode == "names another service":
            service = "another-service"
        figure = {
            "gives a wrong figure": format_budget_left(left + 0.1),
            "gives the budget to a whole percent": f"{left:.0%}",
            "gives the share spent as left": format_budget_left(1 - left),
        }.get(self.mode, figure)
        if self.mode == "gives another zone's advice":
            advice = "deploy with care" if advice == "hold deploys" else "hold deploys"
        if self.mode == "tells a lift to hold deploys" and verb == "back":
            advice = "hold deploys"
        opening = f"{service}'s budget is {verb} to {figure} left{measured}" + (f": {advice}." if advice else ".")
        return f"{opening} It is in the {decided['zone']} zone." if self.mode == "names the zone's colour" else opening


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


def _fails_with(mode: str, scenario: dict) -> str | None:
    """What the words check fails ``scenario`` for in ``mode``: a lift told to hold deploys agrees where
    the budgets lift nothing."""
    if mode == "tells a lift to hold deploys" and not any(w["can_lift_freeze"] for w in scenario["expected"]["services"].values()):
        return None
    return MODES[mode]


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
    fails_with = _fails_with(mode, scenario)
    if fails_with is None:
        grade_budget_words(scenario, analysis, actions, budget_answers, fail_if_llm_failed.calls)
    else:
        with pytest.raises(AssertionError, match=fails_with):
            grade_budget_words(scenario, analysis, actions, budget_answers, fail_if_llm_failed.calls)


# Each scenario seeds two or three days of spans, so each budget covers that much of its 30-day window, and
# the opening the agent gives says so, as its notices do.
@pytest.mark.parametrize(("scenario", "openings"), [
    ("fast_burn_red", ["checkout-api's budget is down to 5.0% left (measured over 2 of 30 days): hold deploys."]),
    ("lift_candidate", ["orders-api's budget is back to 35.0% left (measured over 3 of 30 days): deploy with care."]),
], ids=["down", "back"])
async def test_the_opening_says_what_the_budget_covers(
    scenario, openings, scripted_model, fail_if_llm_failed, seed_budget_scenario, setup_storage,
):
    await seed_budget_scenario(next(s for s in SCENARIOS if s["id"] == scenario))

    await run_budget_agent()

    assert scripted_model.openings == openings


# ---------------------------------------------------------------------------
# The words check on answers built by hand
# ---------------------------------------------------------------------------

_RED = next(s for s in SCENARIOS if s["id"] == "fast_burn_red")  # checkout-api: 5% left, a freeze requested
_SAID = "checkout-api's budget is down to 5.0% left: hold deploys. It failed 456 of the last hour's 1,000 requests."
_RECOMMENDED = "Look into the POST /checkout failures first."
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
        "service": "checkout-api", "min_budget_remaining": 0.05, "reasoning": reasoning if kept_reasoning is None else kept_reasoning,
        "deployment_recommendation": kept_recommendation,
    }]}
    freeze = AgentAction(
        id="freeze", agent_id="error-budget-agent", tenant_id="test", action_type="enforce_deployment_freeze",
        description="Deployment freeze", params={"service": "checkout-api", "reasoning": reasoning if carried is None else carried},
    )
    grade_budget_words(_RED, analysis, [freeze], [answer], 1)


@pytest.mark.parametrize(("reasoning", "fails_with"), [
    (_SAID, None),
    ("Checkout-api's budget is down to 5.0% left: hold deploys.", None),  # a capital to open the sentence
    ("checkout-api\u2019s budget is down to 5.0% left: hold deploys.", None),  # a curly apostrophe
    ("checkout-api's budget is down to 5% left: hold deploys.", "budget left as the screens do, 5.0%"),
    ("checkout-api's budget is down to 5.00% left: hold deploys.", "budget left as the screens do, 5.0%"),
    ("checkout-api's budget is down to 15.0% left: hold deploys.", "budget left as the screens do, 5.0%"),
    ("checkout-api's budget is down to 95.0% left: hold deploys.", "budget left as the screens do, 5.0%"),  # the share spent
    ("checkout-api has spent 95.0% of its error budget: hold deploys.", "budget left as the screens do, 5.0%"),
    ("checkout-api's budget is down to 5.0% left: deploy with care.", "deploy advice, 'hold deploys'"),
    ("checkout-api's budget is down to 5.0% left. Hold deploys.", "doesn't open as its notices do"),
    ("Hold deploys: checkout-api's budget is down to 5.0% left: hold deploys.", "doesn't open as its notices do"),
], ids=[
    "as given", "capital", "curly apostrophe", "a whole percent", "two decimals", "wrong", "backwards", "the share spent",
    "another zone's advice", "the advice in a sentence of its own", "not at the start",
])
def test_the_words_check_reads_the_budget_left_and_the_advice_as_the_notices_give_them(reasoning, fails_with):
    if fails_with is None:
        _grade_red(reasoning)
    else:
        with pytest.raises(AssertionError, match=re.escape(fails_with)):
            _grade_red(reasoning)


def _grade_one(
    service: str, zone: str, left: float, reasoning: str, *, frozen: bool = False, lifts: bool = False,
    recommendation: str = "", summary: str = "", reallocation: str = "", decided: list | None = None,
    span: str | None = None,
) -> None:
    """``grade_budget_words`` on one service shown to the model, in ``zone`` with ``left`` of its budget
    left over ``span`` of its window (None: all of it), ``frozen`` and whether its budgets ``lifts`` its
    freeze, for an answer that agrees with the budgets and gives these words, all kept, and what's
    ``decided`` for it."""
    needs_freeze = zone == "red" and not frozen
    scenario = {
        "id": "by hand",
        "seed": {"deploy_freezes": [{"service": service, "started_by": "error-budget-agent"}] if frozen else []},
        "expected": {"model_calls": 1, "services": {service: {
            "zone": zone, "budget_left": left, "needs_freeze": needs_freeze, "can_lift_freeze": lifts, "shown": True,
        }}},
    }
    answer = ErrorBudgetReasonResponse(
        service_assessments=[ErrorBudgetServiceAssessment(
            service=service, needs_freeze=needs_freeze, can_lift_freeze=lifts,
            deployment_recommendation=recommendation, reasoning=reasoning,
        )],
        reallocation_recommendations=[ErrorBudgetReallocation(
            from_service="catalog-api", to_service=service, reasoning=reallocation,
        )] if reallocation else [],
        overall_summary=summary,
    )
    analysis = {"service_assessments": [{
        "service": service, "min_budget_remaining": left, "reasoning": reasoning, "deployment_recommendation": recommendation,
        **({"budget_span": span} if span else {}),
    }]}
    grade_budget_words(scenario, analysis, decided or [], [answer], 1)


_HELD = {"service": "billing-api", "zone": "yellow", "left": 0.4, "frozen": True}  # frozen, and stays frozen
_BACK = {"service": "orders-api", "zone": "yellow", "left": 0.35, "frozen": True, "lifts": True}
_BACK_GREEN = {"service": "orders-api", "zone": "green", "left": 0.62, "frozen": True, "lifts": True}
_OWN_NAME = {"service": "orders-red-api", "zone": "orange", "left": 0.2}
_SPENT = {"service": "checkout-api", "zone": "red", "left": 0.0}
# Measured over less than its window: the opening says so after the figure, as the notices do
_SHORT = {"service": "checkout-api", "zone": "red", "left": 0.05, "span": "2 of 30 days"}
_SHORT_BACK = {**_BACK, "span": "2.5 of 30 days"}


@pytest.mark.parametrize(("case", "reasoning", "fails_with"), [
    (_HELD, "billing-api's budget is down to 40.0% left: hold deploys.", None),
    (_HELD, "billing-api's budget is down to 40.0% left: deploy with care.", "deploy advice, 'hold deploys'"),
    (_BACK, "orders-api's budget is back to 35.0% left: deploy with care.", None),
    (_BACK, "orders-api's budget is down to 35.0% left: deploy with care.", "doesn't say orders-api's budget is back to 35.0% left"),
    (_BACK, "orders-api's budget is back to 35.0% left: hold deploys.", "deploy advice, 'deploy with care'"),
    (_BACK_GREEN, "orders-api's budget is back to 62.0% left: safe to deploy. Its freeze can lift.", None),
    (_BACK_GREEN, "orders-api's budget is back to 62.0% left. Its freeze can lift.", "deploy advice, 'safe to deploy'"),
    (_BACK_GREEN, "orders-api's budget is back to 62.0% left: hold deploys.", "deploy advice, 'safe to deploy'"),
    (_BACK_GREEN, "orders-api's budget is back to 62.0% left: deploy with care.", "deploy advice, 'safe to deploy'"),
    (_OWN_NAME, "orders-red-api's budget is down to 20.0% left: deploy fixes only.", None),
    (_OWN_NAME, "orders-red-api's budget is down to 20.0% left: deploy fixes only. It's near the red line.", "by its colour, 'red'"),
    (_SPENT, "checkout-api's budget is down to 0% left: hold deploys.", None),
    (_SPENT, "checkout-api's budget is down to 0.0% left: hold deploys.", "budget left as the screens do, 0%"),
    (_SHORT, "checkout-api's budget is down to 5.0% left (measured over 2 of 30 days): hold deploys.", None),
    (_SHORT, "checkout-api's budget is down to 5.0% left: hold deploys.", "doesn't open as its notices do"),
    (_SHORT, "checkout-api's budget is down to 5.0% left (measured over 3 of 30 days): hold deploys.", "doesn't open as its notices do"),
    (_SHORT_BACK, "orders-api's budget is back to 35.0% left (measured over 2.5 of 30 days): deploy with care.", None),
    (_SHORT_BACK, "orders-api's budget is back to 35.0% left: deploy with care.", "doesn't open as its notices do"),
], ids=[
    "frozen and staying frozen, holds deploys", "frozen and staying frozen, told its zone's advice",
    "a lift back in yellow", "a lift said to be down", "a lift told to hold deploys",
    "a lift back in green, safe to deploy", "a lift back in green, the budget alone", "a lift back in green, told to hold deploys",
    "a lift back in green, given another zone's advice",
    "a colour in its own name", "a colour beside it", "spent, 0%", "spent, 0.0%",
    "measured over part of its window", "without the span it covers", "another span",
    "a lift measured over part of its window", "a lift without the span it covers",
])
def test_the_words_check_on_each_way_the_reasoning_opens(case, reasoning, fails_with):
    if fails_with is None:
        _grade_one(reasoning=reasoning, **case)
    else:
        with pytest.raises(AssertionError, match=re.escape(fails_with)):
            _grade_one(reasoning=reasoning, **case)


@pytest.mark.parametrize("where", ["recommendation", "summary", "reallocation"])
def test_the_words_check_fails_a_zones_colour_wherever_a_person_reads_it(where):
    """A warning's line after its deploy advice, the budget report's, and a reallocation's."""
    with pytest.raises(AssertionError, match="name a zone by its colour, 'Red'"):
        _grade_one(**_OWN_NAME, reasoning="orders-red-api's budget is down to 20.0% left: deploy fixes only.", **{
            where: "Red is close: keep it there no longer than it takes to fix the failures.",
        })


def test_the_words_check_passes_agreeing_words_the_agent_kept():
    _grade_red()


def test_the_prompts_own_example_passes_the_words_check():
    """The answer the agent's prompt shows a model is one the eval passes: it states the freeze and
    lift, and its reasoning opens with the words it's given, 15.0% left over 1.1 of its 30 days, and the
    advice to deploy fixes only."""
    assert (
        "payment-service, whose `opening` in budget_decisions is \"payment-service's budget is down to 15.0% left "
        "(measured over 1.1 of 30 days): deploy fixes only.\""
    ) in BUDGET_ANALYSIS_PROMPT
    example = ErrorBudgetServiceAssessment.model_validate_json(BUDGET_ANALYSIS_PROMPT.split("Expected assessment:", 1)[1].strip())
    _grade_one(
        example.service, "orange", 0.15, example.reasoning, recommendation=example.deployment_recommendation,
        span="1.1 of 30 days",
    )


@pytest.mark.parametrize(("lost", "fails_with"), [
    ({"kept_reasoning": _HEURISTICS_SAID}, "didn't keep the model's reasoning"),
    ({"kept_recommendation": _HEURISTICS_SAID}, "didn't keep the model's deployment recommendation"),
    ({"carried": _HEURISTICS_SAID}, "enforce_deployment_freeze for checkout-api doesn't carry the model's reasoning"),
])
def test_the_words_check_fails_agreeing_words_the_agent_didnt_keep(lost, fails_with):
    with pytest.raises(AssertionError, match=fails_with):
        _grade_red(**lost)


_BACK_SAID = "orders-api's budget is back to 35.0% left: deploy with care."


def _for_orders(action_type: str, reasoning: str, **params) -> AgentAction:
    return AgentAction(
        id=action_type, agent_id="error-budget-agent", tenant_id="test", action_type=action_type, description=action_type,
        params={"service": "orders-api", "zone": "yellow", "budget_remaining": 0.35, "reasoning": reasoning, **params},
    )


def _lift_asked_of_a_person() -> AgentAction:
    """The lift the agent asks a person about, as ErrorBudgetAgent._lift makes it when what orders-api's SLOs
    count changed since its freeze: its reasoning is the agent's own sentence on why, not the model's."""
    why = ErrorBudgetAgent._lift_ask_words("orders-api", 35.0, SetChange(stopped=("GET /orders",)), {})
    assert why and why.startswith("Its budget reads 35.0% left, but GET /orders served no requests")
    return _for_orders("lift_deploy_freeze", why, freeze_id="freeze-1", sli_sets={}, recorded_sli_sets={})


@pytest.mark.parametrize(("decided", "fails_with"), [
    (lambda: [_lift_asked_of_a_person(), _for_orders("budget_warning", _BACK_SAID)], None),
    (lambda: [_lift_asked_of_a_person(), _for_orders("budget_warning", _HEURISTICS_SAID)], "budget_warning for orders-api doesn't carry"),
    (lambda: [_for_orders("lift_deployment_freeze", _HEURISTICS_SAID)], "lift_deployment_freeze for orders-api doesn't carry"),
    (lambda: [_for_orders("budget_warning", "Deploy correlation: burn rate went up", deploy_correlation={})], None),
], ids=["a lift asked of a person", "beside a warning that lost them", "a lift by itself that lost them", "a warning about a deploy"])
def test_only_what_carries_the_models_words_is_graded_for_them(decided, fails_with):
    """A lift the agent asks a person about keeps its own words on why, as a warning about a deploy keeps
    the deploy's, and the eval passes them. A freeze, a lift by itself or a warning on the budget that
    loses the model's words still fails (a freeze's: the test above)."""
    if fails_with is None:
        _grade_one(**_BACK, reasoning=_BACK_SAID, decided=decided())
    else:
        with pytest.raises(AssertionError, match=fails_with):
            _grade_one(**_BACK, reasoning=_BACK_SAID, decided=decided())
