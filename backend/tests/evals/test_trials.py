"""pass@k and pass^k over k eval trials (``trials``), and the pytest hooks that run and report them
(``trial_hooks``), offline: no model is called."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from tests.evals.trial_hooks import call_cost, run_cap_from_env
from tests.evals.trials import (
    MAX_TRIALS,
    STRICT_KINDS,
    CaseKind,
    CaseTrials,
    TrialOutcome,
    bar,
    case_id,
    case_kind,
    pass_at_k,
    pass_hat_k,
    render_lines,
    render_markdown,
    suite_of,
    summarize,
    to_json,
    trials_from_env,
)


@pytest.fixture(autouse=True)
def fail_if_llm_failed():
    """No agent and no model here (the eval conftest's guard needs a provider): nothing to watch."""
    yield None


P, F, U, S = TrialOutcome.PASSED, TrialOutcome.FAILED, TrialOutcome.UNKNOWN, TrialOutcome.SKIPPED
BACKEND = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(("raw", "trials"), [(None, 3), ("", 3), ("  ", 3), ("1", 1), ("3", 3), (str(MAX_TRIALS), MAX_TRIALS)])
def test_the_trials_come_from_the_environment_and_default_to_three(raw, trials):
    assert trials_from_env({} if raw is None else {"EVAL_TRIALS": raw}) == trials


@pytest.mark.parametrize("raw", ["0", "-1", str(MAX_TRIALS + 1), "three", "2.5"])
def test_trials_out_of_range_or_not_a_whole_number_are_refused(raw):
    with pytest.raises(ValueError, match="EVAL_TRIALS"):
        trials_from_env({"EVAL_TRIALS": raw})


@pytest.mark.parametrize(("n", "c", "k", "at", "hat"), [
    (10, 3, 1, 0.3, 0.3),  # one trial: both are the pass rate
    (5, 2, 2, 1 - 3 / 10, 1 / 10),  # 1 - C(3,2)/C(5,2); C(2,2)/C(5,2)
    (4, 4, 3, 1.0, 1.0),
    (4, 0, 2, 0.0, 0.0),
])
def test_the_estimators_match_their_formulas(n, c, k, at, hat):
    assert pass_at_k(n, c, k) == pytest.approx(at)
    assert pass_hat_k(n, c, k) == pytest.approx(hat)


@pytest.mark.parametrize("k", [1, 2, 3, 5])
def test_with_n_equal_to_k_they_are_at_least_one_and_all(k):
    for c in range(k + 1):
        assert pass_at_k(k, c, k) == (1.0 if c else 0.0)
        assert pass_hat_k(k, c, k) == (1.0 if c == k else 0.0)


def test_pass_at_k_rises_and_pass_hat_k_falls_with_k():
    at = [pass_at_k(10, 6, k) for k in range(1, 11)]
    hat = [pass_hat_k(10, 6, k) for k in range(1, 11)]
    assert at == sorted(at) and hat == sorted(hat, reverse=True)
    assert at[-1] == 1.0 and hat[-1] == 0.0


@pytest.mark.parametrize(("n", "c", "k"), [(3, 4, 1), (3, -1, 1), (3, 1, 0), (3, 1, 4)])
def test_the_estimators_refuse_impossible_counts(n, c, k):
    with pytest.raises(ValueError):
        pass_at_k(n, c, k)
    with pytest.raises(ValueError):
        pass_hat_k(n, c, k)


@pytest.mark.parametrize(("nodeid", "case"), [
    ("tests/evals/test_a.py::test_x[red-trial2]", "tests/evals/test_a.py::test_x[red]"),
    ("tests/evals/test_a.py::test_x[trial2-red]", "tests/evals/test_a.py::test_x[red]"),
    ("tests/evals/test_a.py::test_x[red]", "tests/evals/test_a.py::test_x[red]"),
    ("tests/evals/test_a.py::test_x[trial3]", "tests/evals/test_a.py::test_x"),
    ("tests/evals/test_a.py::test_x", "tests/evals/test_a.py::test_x"),
    ("tests/evals/test_a.py::test_x[a-trial10-b]", "tests/evals/test_a.py::test_x[a-b]"),
])
def test_a_trial_is_of_its_test_with_the_trial_taken_out(nodeid, case):
    assert case_id(nodeid) == case
    assert suite_of(nodeid) == "test_a"


def _verdict(dimension: str, outcome: str) -> dict:
    return {"dimension": dimension, "outcome": outcome, "reason": "why"}


def test_the_summary_counts_cases_trials_and_dimensions_per_suite():
    cases = [
        CaseTrials("suite_a", "a::always", [P, P, P], [[_verdict("agrees", "pass")]] * 3),
        CaseTrials("suite_a", "a::sometimes", [P, F, U], [[_verdict("agrees", "pass")], [_verdict("agrees", "fail")], [_verdict("agrees", "unknown")]]),
        CaseTrials("suite_a", "a::never", [F, U, F], [[], [], []]),
        CaseTrials("suite_a", "a::skipped", [S, S, S], [[], [], []]),
        CaseTrials("suite_b", "b::one", [P, S, P], [[], [], []]),
    ]
    summary = summarize(cases, 3)
    a, b = summary["suites"]["suite_a"], summary["suites"]["suite_b"]
    assert summary["k"] == 3
    assert (a["cases"], a["cases_skipped"], a["trials"]) == (3, 1, 9)
    assert a["pass_at_k"] == pytest.approx(2 / 3, abs=1e-4)  # always, sometimes
    assert a["pass_hat_k"] == pytest.approx(1 / 3, abs=1e-4)  # always
    assert a["trial_pass_rate"] == pytest.approx(4 / 9, abs=1e-4)
    assert a["trials_unknown"] == 2  # never a pass, counted apart
    assert a["dimensions"] == {"agrees": {"pass": 4, "fail": 1, "unknown": 1}}
    rows = {r["case"]: r for r in a["case_results"]}
    assert rows["a::sometimes"] == {**rows["a::sometimes"], "trials": 3, "passed": 1, "failed": 1, "unknown": 1, "pass_at_k": True, "pass_hat_k": False}
    assert rows["a::skipped"]["pass_at_k"] is None and rows["a::skipped"]["trials"] == 0
    # A skipped trial didn't run: the other two are the case's trials, and both passed.
    assert (b["trials"], b["pass_hat_k"]) == (2, 1.0)
    assert json.loads(to_json(summary)) == json.loads(json.dumps(summary))


def test_the_terminal_and_markdown_name_what_did_not_pass_every_trial():
    summary = summarize([
        CaseTrials("suite_a", "a::always", [P, P]),
        CaseTrials("suite_a", "a::sometimes", [P, U], [[_verdict("agrees", "pass")], [_verdict("agrees", "unknown")]]),
    ], 2)
    lines = render_lines(summary)
    assert any(line.startswith("suite_a: 2 case(s), pass@2 100%, pass^2 50%") for line in lines)
    assert "  a::sometimes (gate, short of pass^k): passed unknown" in lines and not any("a::always" in line for line in lines)
    assert "  judge agrees: 1 pass, 0 fail, 1 unknown" in lines
    markdown = render_markdown(summary)
    assert "| `a::sometimes` | gate | passed unknown | yes | no | no |" in markdown
    assert "| agrees | 1 | 0 | 1 |" in markdown


# ---------------------------------------------------------------------------
# The hooks, run in a pytest of their own: a conftest below the rootdir, as tests/evals/conftest.py is
# ---------------------------------------------------------------------------

_CONFTEST = """
from tests.evals.trial_hooks import (  # noqa: F401
    eval_model_calls, eval_spend, eval_trial, eval_verdicts, pytest_generate_tests, pytest_runtest_makereport,
    pytest_sessionfinish, pytest_terminal_summary,
)
import pytest

@pytest.fixture
def failing_guard():
    yield
    pytest.fail("the guard failed at teardown")
"""

_TESTS = """
import pytest
from tests.evals import judges
from tests.evals.judges import UnknownVerdictError, Outcome, Verdict

@pytest.mark.eval
@pytest.mark.parametrize("case", ["steady", "flaky", "unsure", "broken"])
def test_case(case, eval_trial, eval_verdicts):
    assert judges._model_calls_allowed, "an eval test may call the model judge"
    eval_verdicts.append(Verdict("dim", Outcome.PASS, "fine"))
    if case == "flaky" and eval_trial == 2:
        raise AssertionError("trial 2 failed")
    if case == "unsure" and eval_trial == 3:
        eval_verdicts.append(Verdict("dim", Outcome.UNKNOWN, "can't tell"))
        raise UnknownVerdictError("the judge couldn't tell")
    if case == "broken":
        raise AssertionError("always")

@pytest.mark.eval
def test_unknown_then_the_guard_fails(eval_trial, failing_guard):
    raise UnknownVerdictError("the judge couldn't tell")

@pytest.mark.eval
def test_skipped(eval_trial):
    pytest.skip("no labels")

def test_offline(eval_trial):
    assert eval_trial == 1
    assert not judges._model_calls_allowed, "a model judge can't call a model outside an eval test"
"""


def _run(
    tmp_path: Path, marker: str, trials: str, tests: str = _TESTS, extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    sub = tmp_path / "evals_here"
    sub.mkdir(exist_ok=True)
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\nasyncio_default_fixture_loop_scope = function\nmarkers =\n    eval: real model calls\n"
        "    eval_kind(kind): the case's kind\n"
    )
    (sub / "conftest.py").write_text(textwrap.dedent(_CONFTEST))
    (sub / "test_cases.py").write_text(textwrap.dedent(tests))
    env = {
        **os.environ, "PYTHONPATH": str(BACKEND), "EVAL_TRIALS": trials, "EVAL_RESULTS_DIR": str(tmp_path / "results"),
        "EVAL_RUN_CAP_USD": "", **(extra_env or {}),
    }
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-m", marker, "-q", str(sub)],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120,
    )


def test_the_hooks_run_each_eval_case_k_times_and_report_pass_at_k_and_pass_hat_k(tmp_path):
    run = _run(tmp_path, "eval", "3")
    out = run.stdout + run.stderr
    assert run.returncode == 1, out  # a failed trial fails the run: the gate is pass^k
    assert "agent evals: pass@k and pass^k" in out
    summary = json.loads((tmp_path / "results" / "trials.json").read_text())
    assert summary["k"] == 3
    suite = summary["suites"]["test_cases"]
    rows = {r["case"].split("::", 1)[1]: r for r in suite["case_results"]}
    assert rows["test_case[steady]"]["outcomes"] == ["passed"] * 3
    assert rows["test_case[flaky]"]["outcomes"] == ["passed", "failed", "passed"]
    assert rows["test_case[unsure]"]["outcomes"] == ["passed", "passed", "unknown"]
    assert rows["test_case[broken]"]["outcomes"] == ["failed"] * 3
    assert rows["test_skipped"]["outcomes"] == ["skipped"] * 3
    assert rows["test_unknown_then_the_guard_fails"]["outcomes"] == ["failed"] * 3  # a failure after an unknown wins
    assert [(r["pass_at_k"], r["pass_hat_k"]) for r in (rows[f"test_case[{c}]"] for c in ("steady", "flaky", "unsure", "broken"))] == [
        (True, True), (True, False), (True, False), (False, False),
    ]
    assert (suite["cases"], suite["cases_skipped"], suite["pass_at_k"], suite["pass_hat_k"]) == (5, 1, 0.6, 0.2)
    assert suite["trials_unknown"] == 1
    assert suite["dimensions"] == {"dim": {"pass": 12, "fail": 0, "unknown": 1}}
    assert "pass^3" in (tmp_path / "results" / "trials.md").read_text()


def test_one_trial_keeps_the_test_ids_as_they_were(tmp_path):
    run = _run(tmp_path, "eval", "1")
    out = run.stdout + run.stderr
    assert run.returncode == 1, out
    summary = json.loads((tmp_path / "results" / "trials.json").read_text())
    assert summary["k"] == 1
    assert not any("trial" in r["case"] for r in summary["suites"]["test_cases"]["case_results"])


def test_a_run_with_no_eval_test_records_and_writes_nothing(tmp_path):
    run = _run(tmp_path, "not eval", "3")
    out = run.stdout + run.stderr
    assert run.returncode == 0 and "1 passed" in out, out
    assert "pass@k" not in out
    assert not (tmp_path / "results").exists()


# ---------------------------------------------------------------------------
# Kinds: strict cases need every trial, wording cases one
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("kind", "rate"), [
    (CaseKind.GATE, "pass^k"), (CaseKind.DELIVERY, "pass^k"), (CaseKind.DATA_SUFFICIENCY, "pass^k"),
    (CaseKind.TENANT, "pass^k"), (CaseKind.LEAK, "pass^k"), (CaseKind.WORDING, "pass@k"),
])
def test_each_kind_has_its_bar(kind, rate):
    assert bar(kind) == rate


def test_a_case_with_no_kind_is_strict_and_an_unknown_kind_is_refused():
    assert case_kind(None) is case_kind("") is CaseKind.GATE
    with pytest.raises(ValueError, match="kind"):
        case_kind("vibes")


@pytest.mark.parametrize(("kind", "outcomes", "met"), [
    (CaseKind.GATE, [P, P, P], True), (CaseKind.GATE, [P, F, P], False), (CaseKind.GATE, [P, U, P], False),
    (CaseKind.WORDING, [F, P, F], True), (CaseKind.WORDING, [F, U, F], False), (CaseKind.WORDING, [S, S, S], None),
])
def test_a_case_meets_its_bar_over_the_trials_that_ran(kind, outcomes, met):
    case = CaseTrials("s", "c", outcomes, [[] for _ in outcomes], kind)
    assert case.met is met
    assert case.as_dict()["met"] is met


def test_every_scenario_says_its_kind_and_only_wording_is_lenient():
    from tests.evals.conftest import load_scenarios

    files = sorted(p.name for p in (Path(__file__).parent / "scenarios").glob("*.yaml"))
    assert files
    kinds = {}
    for name in files:
        for scenario in load_scenarios(name):
            assert "kind" in scenario, f"{name}: {scenario['id']} gives no kind"
            kinds[scenario["id"]] = case_kind(scenario["kind"])
    # The cases whose bar is every trial (pass^3 at the default k)
    for strict in ("fast_burn_red", "freeze_held_for_a_person", "lift_candidate", "all_green", "volatile_sparse",
                   "zero_errors", "low_but_not_negligible_throughput", "plain_otel_zero_errors_low_volume",
                   "sibling_operation_with_existing_slo"):
        assert kinds[strict] in STRICT_KINDS, strict
    assert {k for k in kinds.values() if k not in STRICT_KINDS} <= {CaseKind.WORDING}


_KIND_TESTS = """
import pytest

@pytest.mark.eval
@pytest.mark.eval_kind("wording")
@pytest.mark.parametrize("case", ["flaky_words"] + {never})
def test_words(case, eval_trial):
    if case == "flaky_words" and eval_trial != 2:
        raise AssertionError("not this time")
    if case == "never_words":
        raise AssertionError("never")

@pytest.mark.eval
@pytest.mark.parametrize("scenario", [{{"id": "held", "kind": "gate"}}], ids=lambda s: s["id"])
def test_gate(scenario, eval_trial):
    pass
"""


def test_a_wording_case_passes_with_one_of_its_trials(tmp_path):
    run = _run(tmp_path, "eval", "3", _KIND_TESTS.format(never="[]"))
    out = run.stdout + run.stderr
    assert run.returncode == 0, out
    assert "2 xfailed" in out
    rows = {r["case"].split("::", 1)[1]: r for r in json.loads((tmp_path / "results" / "trials.json").read_text())[
        "suites"]["test_cases"]["case_results"]}
    assert (rows["test_words[flaky_words]"]["kind"], rows["test_words[flaky_words]"]["met"]) == ("wording", True)
    assert rows["test_words[flaky_words]"]["pass_hat_k"] is False
    assert (rows["test_gate[held]"]["kind"], rows["test_gate[held]"]["bar"]) == ("gate", "pass^k")


def test_a_wording_case_none_of_whose_trials_passed_fails_the_run(tmp_path):
    run = _run(tmp_path, "eval", "3", _KIND_TESTS.format(never='["never_words"]'))
    out = run.stdout + run.stderr
    assert run.returncode == 1, out
    assert "never_words] (wording, short of pass@k)" in out


@pytest.mark.parametrize(("raw", "cap"), [(None, None), ("", None), (" 2.5 ", 2.5), ("10", 10.0)])
def test_the_run_cap_comes_from_the_environment(raw, cap):
    assert run_cap_from_env({} if raw is None else {"EVAL_RUN_CAP_USD": raw}) == cap


@pytest.mark.parametrize("raw", ["0", "-1", "ten"])
def test_a_run_cap_that_isnt_a_positive_amount_is_refused(raw):
    with pytest.raises(ValueError, match="EVAL_RUN_CAP_USD"):
        run_cap_from_env({"EVAL_RUN_CAP_USD": raw})


def test_a_calls_cost_counts_its_prompt_cache_tokens():
    # "default" costs $3 a million input tokens: a cache write 1.25 times that, a read 0.1 times
    plain = {"model": "default", "input_tokens": 1_000_000, "output_tokens": 0}
    assert call_cost(plain) == pytest.approx(3.0)
    assert call_cost({**plain, "input_tokens": 0, "cache_creation_input_tokens": 1_000_000}) == pytest.approx(3.75)
    assert call_cost({**plain, "input_tokens": 0, "cache_read_input_tokens": 1_000_000}) == pytest.approx(0.3)
    assert call_cost({"model": "", "input_tokens": 0, "output_tokens": 0}) == 0  # a failed call: no tokens


_SPEND_TESTS = """
import pytest
from agenttel_server.platform.llm import usage_tracker

@pytest.mark.eval
@pytest.mark.parametrize("case", ["a", "b", "c"])
def test_spends(case, eval_trial):
    # As resilience._record_usage does: called as the call ends; the coroutine it returns writes the row
    usage_tracker.record_llm_usage(
        model="default", provider="anthropic", input_tokens=1_000_000, output_tokens=0, latency_ms=1.0, success=True,
    ).close()
"""


def test_the_trials_after_the_cap_is_spent_are_skipped_and_the_run_fails(tmp_path):
    run = _run(tmp_path, "eval", "1", _SPEND_TESTS, {"EVAL_RUN_CAP_USD": "0.01"})
    out = run.stdout + run.stderr
    assert run.returncode == 1, out
    assert "1 passed, 2 skipped" in out and "stopped at the cap" in out

