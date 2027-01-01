"""The pytest side of k trials (``trials``) and judge verdicts (``judges``), for tests marked ``eval``.

The eval conftest imports these by name, which registers them for ``tests/evals/``:

    pytest_generate_tests       runs each eval test ``EVAL_TRIALS`` times, ids ``...-trial1`` to ``-trialk``
    eval_trial                  the trial a test is (1 when there's one), autouse so every test has it
    eval_verdicts               the judge verdicts a test records, for the summary
    eval_model_calls            autouse: lets ``ModelJudge`` call a model in an eval test, and nowhere else
    eval_spend                  autouse: once ``EVAL_RUN_CAP_USD`` is spent, the trials left are skipped
    pytest_runtest_makereport   each eval trial's outcome: passed, failed, unknown (``UnknownVerdictError``),
                                skipped; with k > 1 a wording case's failed trial is reported as xfailed
    pytest_sessionfinish        the run fails when a wording case passed none of its trials, or the cap ran out
    pytest_terminal_summary     pass@k and pass^k per suite in the terminal, and in ``trials.json`` and
                                ``trials.md`` in ``EVAL_RESULTS_DIR`` (``tests/evals/results/``)

A case's kind (``trials.CaseKind``) is its ``eval_kind`` marker's, or its ``scenario`` parameter's ``kind``;
gate when neither says. Strict kinds need every trial (pass^k), so their failed trials fail as they are.

A run with no eval test (the normal suite and its offline replays) records and writes nothing.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from agenttel_server.platform.llm import usage_tracker
from agenttel_server.platform.llm.cost import compute_cost
from tests.evals.judges import UnknownVerdictError, Verdict, model_calls_allowed
from tests.evals.trials import (
    STRICT_KINDS,
    CaseKind,
    CaseTrials,
    TrialOutcome,
    case_id,
    case_kind,
    render_lines,
    render_markdown,
    suite_of,
    summarize,
    to_json,
    trial_id,
    trials_from_env,
)

RESULTS_DIR_ENV = "EVAL_RESULTS_DIR"
DEFAULT_RESULTS_DIR = Path(__file__).parent / "results"
RUN_CAP_ENV = "EVAL_RUN_CAP_USD"

# nodeid -> (suite, case, kind, trial, outcome, verdicts), for this run's eval trials
_trials: dict[str, dict] = {}
# What this run's model calls cost so far (platform/llm/cost.py's prices), and whether the cap stopped it
_spend = {"usd": 0.0, "capped": False}


def run_cap_from_env(environ: dict[str, str] | None = None) -> float | None:
    """``EVAL_RUN_CAP_USD``: the most a run may spend on model calls, in US dollars; None when unset or blank."""
    raw = (os.environ if environ is None else environ).get(RUN_CAP_ENV, "").strip()
    if not raw:
        return None
    try:
        cap = float(raw)
    except ValueError:
        raise ValueError(f"{RUN_CAP_ENV} must be a number of US dollars, not {raw!r}") from None
    if not cap > 0:
        raise ValueError(f"{RUN_CAP_ENV} must be more than 0, not {raw!r}")
    return cap


def call_cost(usage: dict) -> float:
    """What one recorded model call cost, in US dollars, at ``cost.py``'s prices. Anthropic's ``input_tokens``
    leaves out the prompt cache's tokens, which are billed too: a cache write at 1.25 times the input price, a
    read at 0.1 times, so they're added here (where a provider counts them inside ``input_tokens`` too, the cap
    counts a little more than was spent, never less)."""
    billed_input = (
        usage.get("input_tokens", 0)
        + 1.25 * usage.get("cache_creation_input_tokens", 0)
        + 0.1 * usage.get("cache_read_input_tokens", 0)
    )
    return compute_cost(usage.get("model", ""), round(billed_input), usage.get("output_tokens", 0))


def kind_of(item: pytest.Item) -> CaseKind:
    marker = item.get_closest_marker("eval_kind")
    if marker is not None:
        return case_kind(marker.args[0] if marker.args else None)
    scenario = getattr(getattr(item, "callspec", None), "params", {}).get("scenario")
    return case_kind(scenario.get("kind") if isinstance(scenario, dict) else None)


def _is_eval(node) -> bool:
    return node.get_closest_marker("eval") is not None


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    if "eval_trial" not in metafunc.fixturenames or not _is_eval(metafunc.definition):
        return
    trials = trials_from_env()
    if trials > 1:
        metafunc.parametrize("eval_trial", range(1, trials + 1), ids=trial_id, indirect=True)


@pytest.fixture(autouse=True)
def eval_trial(request: pytest.FixtureRequest) -> int:
    """Which of the case's trials this test is: 1 to ``EVAL_TRIALS``."""
    return int(getattr(request, "param", 1))


@pytest.fixture
def eval_verdicts(request: pytest.FixtureRequest) -> list[Verdict]:
    """The judge verdicts this test records: append each, and the summary reports them per dimension."""
    verdicts: list[Verdict] = []
    request.node.eval_verdicts = verdicts
    return verdicts


@pytest.fixture(autouse=True)
def eval_model_calls(request: pytest.FixtureRequest):
    """A model judge may call a model only in a test marked eval."""
    if not _is_eval(request.node):
        yield
        return
    with model_calls_allowed():
        yield


@pytest.fixture(autouse=True)
def eval_spend(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    """In an eval test, count what each model call costs as it's recorded; once the run's cap is spent, skip."""
    if not _is_eval(request.node):
        yield
        return
    cap = run_cap_from_env()
    if cap is not None and _spend["usd"] >= cap:
        _spend["capped"] = True
        pytest.skip(f"this run's cap of ${cap:.2f} ({RUN_CAP_ENV}) is spent")
    record = usage_tracker.record_llm_usage

    def counted(**usage):  # called as the call ends (resilience._record_usage), before its row is written
        _spend["usd"] += call_cost(usage)
        return record(**usage)

    monkeypatch.setattr(usage_tracker, "record_llm_usage", counted)
    yield


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo):
    outcome = yield
    report = outcome.get_result()
    if not _is_eval(item):
        return
    params = getattr(getattr(item, "callspec", None), "params", {})
    record = _trials.setdefault(item.nodeid, {
        "suite": suite_of(item.nodeid), "case": case_id(item.nodeid), "kind": kind_of(item),
        "trial": int(params.get("eval_trial", 1)), "outcome": TrialOutcome.PASSED,
    })
    if report.skipped and record["outcome"] is TrialOutcome.PASSED:
        record["outcome"] = TrialOutcome.SKIPPED
    elif report.failed:
        unknown = call.excinfo is not None and call.excinfo.errisinstance(UnknownVerdictError)
        if unknown and record["outcome"] is TrialOutcome.PASSED:
            record["outcome"] = TrialOutcome.UNKNOWN
        elif not unknown:
            record["outcome"] = TrialOutcome.FAILED  # a failure after an unknown (the guard's, at teardown) wins
        if report.when == "call" and record["kind"] not in STRICT_KINDS and trials_from_env() > 1:
            # One of k: whether the case met pass@k is known once its trials have run (pytest_sessionfinish)
            report.outcome = "skipped"
            report.wasxfail = f"a {record['kind'].value} case needs one of its trials to pass (pass@k): " + (
                call.excinfo.exconly()[:300] if call.excinfo is not None else "failed"
            )
    record["verdicts"] = [v.as_dict() for v in getattr(item, "eval_verdicts", [])]


def collected() -> list[CaseTrials]:
    """This run's eval trials, per case, in trial order."""
    cases: dict[tuple[str, str], CaseTrials] = {}
    for record in sorted(_trials.values(), key=lambda r: (r["suite"], r["case"], r["trial"])):
        case = cases.setdefault(
            (record["suite"], record["case"]), CaseTrials(record["suite"], record["case"], kind=record["kind"]),
        )
        case.outcomes.append(record["outcome"])
        case.verdicts.append(record.get("verdicts", []))
    return list(cases.values())


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Fail the run for what no single trial's test failed: a wording case none of whose trials passed, or a run
    the cap stopped before every trial ran."""
    if any(c.met is False and c.kind not in STRICT_KINDS for c in collected()) or _spend["capped"]:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_terminal_summary(terminalreporter, exitstatus, config) -> None:
    if not _trials:
        return
    summary = summarize(collected(), trials_from_env())
    summary["spent_usd"] = round(_spend["usd"], 4)
    summary["capped"] = _spend["capped"]
    terminalreporter.section("agent evals: pass@k and pass^k")
    for line in render_lines(summary):
        terminalreporter.write_line(line)
    if _spend["capped"]:
        terminalreporter.write_line(f"stopped at the cap ({RUN_CAP_ENV}): the trials after it were skipped, so the run fails")
    results = Path(os.environ.get(RESULTS_DIR_ENV) or DEFAULT_RESULTS_DIR)
    results.mkdir(parents=True, exist_ok=True)
    (results / "trials.json").write_text(to_json(summary) + "\n")
    (results / "trials.md").write_text(render_markdown(summary) + "\n")
    terminalreporter.write_line(f"written: {results / 'trials.json'}, {results / 'trials.md'}")
