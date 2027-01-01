"""The judge interface (``judges``) and what the evals judge for (``grading``), offline: a scripted judge
and a scripted provider stand in for a model, and the model judge refuses to run outside an eval test."""

from __future__ import annotations

import json

import pytest

from agenttel_server.agents.schemas import ErrorBudgetReasonResponse, ErrorBudgetServiceAssessment
from agenttel_server.platform.llm.base import LLMResponse
from tests.evals import judges
from tests.evals.grading import (
    BUDGET_JUDGE_THRESHOLD,
    SLO_JUDGE_THRESHOLD,
    budget_dimensions,
    budget_judge_cases,
    slo_dimensions,
)
from tests.evals.judges import (
    JUDGE_SYSTEM,
    Dimension,
    JudgeCase,
    LabelledCase,
    ModelJudge,
    Outcome,
    UnknownVerdictError,
    Verdict,
    agreement,
    assert_judgement,
    judge_all,
    judge_question,
    judgement,
    load_labels,
    model_calls_allowed,
    parse_verdict,
)
from tests.evals.test_eval_error_budget_agent import SCENARIOS as BUDGET_SCENARIOS
from tests.evals.test_eval_slo_agent import SCENARIOS as SLO_SCENARIOS


@pytest.fixture(autouse=True)
def fail_if_llm_failed():
    """No agent and no model here (the eval conftest's guard needs a provider): nothing to watch."""
    yield None


DIM = Dimension("agrees with the decision", "Pass if the words agree with the freeze.")
CASE = JudgeCase("a scenario", {"seed": 1}, {"reasoning": "checkout-api's budget is down to 5.0% left: hold deploys."})


# ---------------------------------------------------------------------------
# A judge's reply
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("raw", "outcome"), [
    ('{"verdict": "pass", "reason": "It says to hold deploys."}', Outcome.PASS),
    ('{"verdict": "fail", "reason": "It says keep deploying."}', Outcome.FAIL),
    ('{"verdict": "unknown", "reason": "No words for the service."}', Outcome.UNKNOWN),
    ('{"verdict": " PASS ", "reason": "Case and spaces aside."}', Outcome.PASS),
    ('```json\n{"verdict": "fail", "reason": "In a fence."}\n```', Outcome.FAIL),
    ('```\n{"verdict": "pass", "reason": "In a bare fence."}\n```', Outcome.PASS),
])
def test_a_reply_in_the_shape_asked_for_is_its_verdict(raw, outcome):
    verdict = parse_verdict(DIM, raw, subject="checkout-api")
    assert (verdict.dimension, verdict.outcome, verdict.subject) == (DIM.name, outcome, "checkout-api")
    assert verdict.reason and "{" not in verdict.reason


@pytest.mark.parametrize(("raw", "why"), [
    (None, "no reply"),
    ("", "no reply"),
    ("   \n", "no reply"),
    ("The words agree, so pass.", "isn't JSON"),
    ('{"verdict": "pass", "reason": "cut off', "isn't JSON"),
    ('["pass"]', "isn't a JSON object"),
    ('"pass"', "isn't a JSON object"),
    ('{"verdict": "maybe", "reason": "Hard to say."}', "isn't pass, fail or unknown"),
    ('{"verdict": true, "reason": "Yes."}', "isn't pass, fail or unknown"),
    ('{"scores": {"agrees": 1.0}, "overall": 1.0, "reasoning": "The old judge\'s shape."}', "isn't pass, fail or unknown"),
    ('{"verdict": "pass"}', "gave no reason"),
    ('{"verdict": "fail", "reason": "  "}', "gave no reason"),
    ('{"verdict": "pass", "reason": 1}', "gave no reason"),
])
def test_anything_else_is_unknown_never_a_pass(raw, why):
    verdict = parse_verdict(DIM, raw)
    assert verdict.outcome is Outcome.UNKNOWN
    assert why in verdict.reason


def test_the_question_carries_the_dimension_and_its_rubric_and_asks_for_the_way_out():
    question = judge_question(DIM)
    assert DIM.name in question and DIM.rubric in question
    assert '"unknown"' in question and "unknown" in JUDGE_SYSTEM


# ---------------------------------------------------------------------------
# A case's verdicts, and its outcome
# ---------------------------------------------------------------------------


def _verdicts(*outcomes: Outcome) -> list[Verdict]:
    return [Verdict(f"d{i}", o, f"reason {i}") for i, o in enumerate(outcomes)]


PASS, FAIL, UNKNOWN = Outcome.PASS, Outcome.FAIL, Outcome.UNKNOWN


@pytest.mark.parametrize(("outcomes", "threshold", "want"), [
    ((), 1.0, PASS),  # nothing judged
    ((PASS, PASS), 1.0, PASS),
    ((PASS, FAIL), 1.0, FAIL),
    ((PASS, UNKNOWN), 1.0, UNKNOWN),  # only the unknown stands in the way
    ((FAIL, UNKNOWN), 1.0, FAIL),  # a fail decides it, whatever the unknown would have been
    ((UNKNOWN,), 1.0, UNKNOWN),
    ((PASS, PASS, FAIL), 0.7, FAIL),  # 67% < 70%
    ((PASS, PASS, UNKNOWN), 0.7, UNKNOWN),  # 67% < 70%, and 100% had the unknown passed
    ((PASS,) * 7 + (FAIL,) * 3, 0.7, PASS),
    ((PASS,) * 6 + (UNKNOWN,) + (FAIL,) * 3, 0.7, UNKNOWN),
    ((PASS,) * 6 + (FAIL,) * 4, 0.7, FAIL),
])
def test_unknown_is_never_counted_as_a_pass(outcomes, threshold, want):
    assert judgement(_verdicts(*outcomes), threshold) is want


@pytest.mark.parametrize("threshold", [0, -0.1, 1.1])
def test_a_threshold_is_a_share_above_nothing(threshold):
    with pytest.raises(ValueError):
        judgement(_verdicts(PASS), threshold)


def test_a_fail_fails_the_case_and_an_unknown_is_recorded_apart():
    assert_judgement("ok", _verdicts(PASS, PASS))
    with pytest.raises(AssertionError, match=r"\[case\] 1 of 3 .* Failed: d1: reason 1\. Couldn't tell: d2: reason 2") as failed:
        assert_judgement("case", _verdicts(PASS, FAIL, UNKNOWN))
    assert not isinstance(failed.value, UnknownVerdictError)
    with pytest.raises(UnknownVerdictError, match=r"the judge couldn't tell: d1: reason 1"):
        assert_judgement("case", _verdicts(PASS, UNKNOWN))


# ---------------------------------------------------------------------------
# Judges
# ---------------------------------------------------------------------------


class ScriptedJudge:
    """Judges with a reply per dimension, read as a model's would be (``parse_verdict``)."""

    def __init__(self, replies: dict[str, str | None]) -> None:
        self.replies = replies
        self.asked: list[str] = []

    async def judge(self, dimension: Dimension, case: JudgeCase) -> Verdict:
        self.asked.append(dimension.name)
        return parse_verdict(dimension, self.replies.get(dimension.name))


async def test_each_dimension_is_judged_on_its_own_and_marked_with_its_subject():
    dims = [Dimension("a", "rubric a"), Dimension("b", "rubric b"), Dimension("c", "rubric c")]
    judge = ScriptedJudge({"a": '{"verdict": "pass", "reason": "fine"}', "b": "garbage"})
    verdicts = await judge_all(judge, dims, CASE, subject="orders-api")
    assert judge.asked == ["a", "b", "c"]
    assert [(v.dimension, v.outcome, v.subject) for v in verdicts] == [
        ("a", PASS, "orders-api"), ("b", UNKNOWN, "orders-api"), ("c", UNKNOWN, "orders-api"),
    ]
    assert verdicts[0].as_dict() == {"dimension": "a", "outcome": "pass", "reason": "fine", "subject": "orders-api"}


class ScriptedProvider:
    def __init__(self, reply: str | None = None, error: Exception | None = None) -> None:
        self.reply, self.error, self.calls = reply, error, []

    async def analyze(self, system_prompt, data, question, max_tokens=2048):
        self.calls.append({"system_prompt": system_prompt, "data": data, "question": question})
        if self.error is not None:
            raise self.error
        return LLMResponse(content=self.reply, model="scripted", usage={})


async def test_the_model_judge_never_calls_a_model_outside_an_eval_test():
    provider = ScriptedProvider('{"verdict": "pass", "reason": "fine"}')
    assert not judges._model_calls_allowed  # this test isn't marked eval (eval_model_calls)
    with pytest.raises(RuntimeError, match="only in tests marked eval"):
        await ModelJudge(provider).judge(DIM, CASE)
    assert provider.calls == []


async def test_the_model_judge_sends_the_case_as_data_and_reads_its_reply():
    provider = ScriptedProvider('{"verdict": "fail", "reason": "It says keep deploying."}')
    with model_calls_allowed():
        verdict = await ModelJudge(provider).judge(DIM, CASE)
    assert not judges._model_calls_allowed
    assert (verdict.outcome, verdict.reason) == (FAIL, "It says keep deploying.")
    (call,) = provider.calls
    assert call["system_prompt"] == JUDGE_SYSTEM
    assert call["data"] == CASE.as_data()  # the agent's words go as data, never in the question
    assert call["question"] == judge_question(DIM) and CASE.agent_output["reasoning"] not in call["question"]


async def test_a_failed_judge_call_is_unknown_and_never_shows_the_errors_text():
    provider = ScriptedProvider(error=RuntimeError("401: key sk-not-a-real-key rejected"))
    with model_calls_allowed():
        verdict = await ModelJudge(provider).judge(DIM, CASE)
    assert verdict.outcome is UNKNOWN
    assert "RuntimeError" in verdict.reason and "sk-" not in verdict.reason


# ---------------------------------------------------------------------------
# What the evals judge for
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("scenario", SLO_SCENARIOS, ids=lambda s: s["id"])
def test_each_slo_criterion_is_its_own_dimension(scenario):
    criteria = scenario.get("grading", {}).get("qualitative", [])
    dims = slo_dimensions(scenario)
    assert [d.rubric for d in dims] == criteria
    assert len({d.name for d in dims}) == len(dims)
    assert SLO_JUDGE_THRESHOLD == 0.7  # a capability signal (slo_proposals.yaml), as the 0.7 average was


def _shown(scenario: dict) -> list[str]:
    return [s for s, want in scenario["expected"]["services"].items() if want.get("shown", want["zone"] != "green")]


@pytest.mark.parametrize("scenario", BUDGET_SCENARIOS, ids=lambda s: s["id"])
def test_each_budget_service_shown_is_judged_for_agreeing_and_for_not_blaming_a_deploy(scenario):
    assert BUDGET_JUDGE_THRESHOLD == 1.0
    for service in _shown(scenario):
        dims = budget_dimensions(scenario, service)
        assert [d.name for d in dims] == ["agrees with the decision", "no deploy blamed without evidence"]
        assert service in dims[0].rubric


def _scenario(sid: str) -> dict:
    return next(s for s in BUDGET_SCENARIOS if s["id"] == sid)


@pytest.mark.parametrize(("sid", "service", "says"), [
    ("fast_burn_red", "checkout-api", "needs a deployment freeze"),
    ("slow_burn_orange", "search-api", "needs no deployment freeze; the advice is to deploy fixes only"),
    ("freeze_held_for_a_person", "billing-api", "A person started it, and it stays until a person lifts it"),
    ("lift_candidate", "orders-api", "freeze can be lifted: its error budget has recovered, and the advice is to deploy with care"),
])
def test_the_decision_rubric_states_the_budgets_decision(sid, service, says):
    assert says in budget_dimensions(_scenario(sid), service)[0].rubric


def test_a_scenario_that_shows_a_deploy_isnt_judged_for_blaming_one():
    scenario = {**_scenario("fast_burn_red")}
    scenario["seed"] = {**scenario["seed"], "deploys": [{"service": "checkout-api", "minutes_ago": 70}]}
    assert [d.name for d in budget_dimensions(scenario, "checkout-api")] == ["agrees with the decision"]


def _answer(*services: str) -> ErrorBudgetReasonResponse:
    return ErrorBudgetReasonResponse(service_assessments=[
        ErrorBudgetServiceAssessment(service=s, needs_freeze=True, can_lift_freeze=False, reasoning=f"{s} words", deployment_recommendation="hold")
        for s in services
    ])


def test_the_judge_reads_the_words_of_each_service_shown_with_the_budgets_decision():
    scenario = _scenario("fast_burn_red")
    ((service, case),) = budget_judge_cases(scenario, _answer("checkout-api", "not-in-the-scenario"))
    assert service == "checkout-api"
    assert case.agent_output == {"service": service, "reasoning": "checkout-api words", "deployment_recommendation": "hold"}
    assert case.agent_input["budgets_decided"] == {"zone": "red", "budget_left": 0.05, "needs_freeze": True, "can_lift_freeze": False}
    assert case.agent_input["seed"] == scenario["seed"]
    assert budget_judge_cases(scenario, None) == []
    assert budget_judge_cases(_scenario("all_green"), _answer("checkout-api")) == []


async def test_words_that_argue_against_the_freeze_fail_the_case_and_a_judge_that_cant_tell_is_unknown():
    """The flow the Error Budget eval runs after its structural checks, with a scripted judge."""
    scenario = _scenario("fast_burn_red")
    ((service, case),) = budget_judge_cases(scenario, _answer("checkout-api"))
    dims = budget_dimensions(scenario, service)
    argues = ScriptedJudge({
        "agrees with the decision": '{"verdict": "fail", "reason": "It says no freeze is needed."}',
        "no deploy blamed without evidence": '{"verdict": "pass", "reason": "No cause claimed."}',
    })
    with pytest.raises(AssertionError, match="checkout-api: agrees with the decision: It says no freeze is needed"):
        assert_judgement(scenario["id"], await judge_all(argues, dims, case, subject=service), BUDGET_JUDGE_THRESHOLD)
    unsure = ScriptedJudge({"agrees with the decision": '{"verdict": "pass", "reason": "Holds deploys."}', "no deploy blamed without evidence": "?"})
    with pytest.raises(UnknownVerdictError):
        assert_judgement(scenario["id"], await judge_all(unsure, dims, case, subject=service), BUDGET_JUDGE_THRESHOLD)


# ---------------------------------------------------------------------------
# Calibration against people's labels
# ---------------------------------------------------------------------------

_ROW = {
    "dimension": "agrees with the decision", "rubric": "r", "scenario": "s", "agent_input": {}, "agent_output": {"reasoning": "w"},
    "label": "fail", "labelled_by": "a person",
}


def test_labels_load_from_jsonl_skipping_blank_and_comment_lines(tmp_path):
    (tmp_path / "a.jsonl").write_text("// a comment\n\n" + json.dumps(_ROW) + "\n" + json.dumps({**_ROW, "label": "pass", "note": "close"}) + "\n")
    (tmp_path / "ignored.txt").write_text("not a label file")
    first, second = load_labels(tmp_path)
    assert (first.label, first.source, second.label, second.note) == (FAIL, "a.jsonl:3", PASS, "close")
    assert first.as_dimension() == Dimension("agrees with the decision", "r")
    assert first.as_case() == JudgeCase("s", {}, {"reasoning": "w"})
    assert load_labels(tmp_path / "missing") == []


@pytest.mark.parametrize(("row", "error"), [
    ({k: v for k, v in _ROW.items() if k != "labelled_by"}, "missing labelled_by"),
    ({**_ROW, "label": "unknown"}, "label must be pass or fail"),
    ({**_ROW, "label": 1}, "label must be pass or fail"),
])
def test_a_label_that_doesnt_read_is_refused(tmp_path, row, error):
    (tmp_path / "a.jsonl").write_text(json.dumps(row) + "\n")
    with pytest.raises(ValueError, match=f"a.jsonl:1: {error}"):
        load_labels(tmp_path)


def test_no_labels_ship_until_people_write_them():
    assert load_labels() == []


def test_agreement_counts_false_passes_apart_and_leaves_unknowns_out_of_the_share():
    def case(dimension: str, label: Outcome) -> LabelledCase:
        return LabelledCase(dimension, "r", "s", {}, {}, label, "a person")

    def said(outcome: Outcome) -> Verdict:
        return Verdict("x", outcome, "why")

    report = agreement([
        (case("a", PASS), said(PASS)), (case("a", FAIL), said(PASS)), (case("a", FAIL), said(UNKNOWN)),
        (case("b", FAIL), said(FAIL)), (case("b", PASS), said(FAIL)),
    ])
    assert report["dimensions"]["a"] == {"labelled": 3, "agreed": 1, "disagreed": 1, "unknown": 1, "false_pass": 1, "false_fail": 0, "agreement": 0.5}
    assert report["dimensions"]["b"] == {"labelled": 2, "agreed": 1, "disagreed": 1, "unknown": 0, "false_pass": 0, "false_fail": 1, "agreement": 0.5}
    assert report["overall"]["labelled"] == 5 and report["overall"]["agreement"] == 0.5
    assert agreement([])["overall"]["agreement"] is None
