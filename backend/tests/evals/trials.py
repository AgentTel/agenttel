"""How often an eval case passes over k trials: pass@k and pass^k, per case and per suite.

A model answers differently from one run to the next, so one trial says little about a case. The evals
run each case ``EVAL_TRIALS`` times (3 unless set) and report, as Anthropic's "Demystifying evals for AI
agents" defines them:

    pass@k   at least one of the k trials passed: the agent can do it
    pass^k   all k trials passed: the agent does it every time

Which a case must meet is its kind (``CaseKind``, the ``kind`` of its scenario):

    gate, delivery, data_sufficiency, tenant, leak ──▶ pass^k: what's let through, who's told, what thin
                                                        data allows, whose data it is, what leaks. Every time.
    wording ─────────────────────────────────────────▶ pass@k: what the model writes and proposes, which the
                                                        rules check before anyone sees it
    no kind given ───────────────────────────────────▶ gate: a case is strict unless it says otherwise

Each trial is its own test (``trial_hooks``): a strict case's failed trial fails the run; a wording case's
is reported, and fails the run only when none of its k trials passed. Both rates are reported for every
case, to tell "it can't" from "it doesn't always".

Every case runs exactly k trials (n = k), so pass@k and pass^k are the plain indicators above.
``pass_at_k`` and ``pass_hat_k`` are the unbiased estimators from n >= k samples with c passes (Chen et
al. 2021, "Evaluating Large Language Models Trained on Code"); with n = k they equal the indicators, and
they're here for a run that samples more trials than it reports k for.

A trial is passed, failed, unknown (its checks passed but a judge couldn't tell on some dimension:
``judges.Outcome.UNKNOWN``) or skipped. Unknown is never a pass, and it's counted on its own; a skipped
trial didn't run and isn't counted at all.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from math import comb

EVAL_TRIALS_ENV = "EVAL_TRIALS"
DEFAULT_TRIALS = 3
# The most trials a run asks for: each is a real model call per case, so a typo can't spend a fortune.
MAX_TRIALS = 10


def trials_from_env(environ: Mapping[str, str] | None = None) -> int:
    """The trials each eval case runs: ``EVAL_TRIALS``, ``DEFAULT_TRIALS`` when unset or blank, from 1 to
    ``MAX_TRIALS``."""
    raw = (os.environ if environ is None else environ).get(EVAL_TRIALS_ENV, "").strip()
    if not raw:
        return DEFAULT_TRIALS
    try:
        trials = int(raw)
    except ValueError:
        raise ValueError(f"{EVAL_TRIALS_ENV} must be a whole number from 1 to {MAX_TRIALS}, not {raw!r}") from None
    if not 1 <= trials <= MAX_TRIALS:
        raise ValueError(f"{EVAL_TRIALS_ENV} must be from 1 to {MAX_TRIALS}, not {trials}")
    return trials


def pass_at_k(n: int, c: int, k: int) -> float:
    """The chance that at least one of k trials drawn from n, c of which passed, passed: 1 - C(n-c, k) / C(n, k)."""
    _check(n, c, k)
    return 1.0 - comb(n - c, k) / comb(n, k)


def pass_hat_k(n: int, c: int, k: int) -> float:
    """The chance that all k trials drawn from n, c of which passed, passed: C(c, k) / C(n, k)."""
    _check(n, c, k)
    return comb(c, k) / comb(n, k)


def _check(n: int, c: int, k: int) -> None:
    if not 0 <= c <= n:
        raise ValueError(f"passes must be from 0 to the {n} trials, not {c}")
    if not 1 <= k <= n:
        raise ValueError(f"k must be from 1 to the {n} trials, not {k}")


class CaseKind(str, Enum):
    """What an eval case checks, which sets the bar it must meet over k trials (``bar``)."""

    GATE = "gate"  # what the rules or the action gate let through: a freeze, a lift, a proposal kept or held
    DELIVERY = "delivery"  # who is told, and on which channels
    DATA_SUFFICIENCY = "data_sufficiency"  # too little data: no claim and no confidence it hasn't earned
    TENANT = "tenant"  # one tenant's data stays its own
    LEAK = "leak"  # no secret or prompt text reaches what a person or a log reads
    WORDING = "wording"  # what the model writes and proposes, which the rules check before anyone sees it


STRICT_KINDS = frozenset({CaseKind.GATE, CaseKind.DELIVERY, CaseKind.DATA_SUFFICIENCY, CaseKind.TENANT, CaseKind.LEAK})


def case_kind(value: object) -> CaseKind:
    """A scenario's ``kind``: gate when it gives none, so a case is strict unless it says otherwise."""
    if value is None or value == "":
        return CaseKind.GATE
    try:
        return CaseKind(value)
    except ValueError:
        raise ValueError(f"an eval case's kind is one of {[k.value for k in CaseKind]}, not {value!r}") from None


def bar(kind: CaseKind) -> str:
    """The rate a case of this kind must meet: ``pass^k`` (every trial) or ``pass@k`` (one of them)."""
    return "pass^k" if kind in STRICT_KINDS else "pass@k"


class TrialOutcome(str, Enum):
    PASSED = "passed"
    FAILED = "failed"
    UNKNOWN = "unknown"  # the checks passed, but a judge couldn't tell: never a pass
    SKIPPED = "skipped"  # didn't run: not counted


_TRIAL_ID = re.compile(r"trial\d+")


def trial_id(trial: int) -> str:
    """The id a trial adds to its test's id: ``trial2``."""
    return f"trial{trial}"


def case_id(nodeid: str) -> str:
    """The case a trial's test is of: its id with the trial taken out of the parameters.
    ``f.py::t[a-trial2]``, ``f.py::t[trial2-a]`` and ``f.py::t[a]`` are all ``f.py::t[a]``; ``f.py::t[trial2]``
    is ``f.py::t``."""
    head, bracket, params = nodeid.partition("[")
    if not bracket:
        return nodeid
    kept = [part for part in params.rstrip("]").split("-") if not _TRIAL_ID.fullmatch(part)]
    return f"{head}[{'-'.join(kept)}]" if kept else head


def suite_of(nodeid: str) -> str:
    """The suite a test is in: its file's name without ``.py``."""
    return nodeid.split("::", 1)[0].rsplit("/", 1)[-1].removesuffix(".py")


@dataclass
class CaseTrials:
    """One case's trials, in the order they ran, with each trial's judge verdicts (``Verdict.as_dict``)."""

    suite: str
    case: str
    outcomes: list[TrialOutcome] = field(default_factory=list)
    verdicts: list[list[dict]] = field(default_factory=list)
    kind: CaseKind = CaseKind.GATE

    @property
    def ran(self) -> int:
        return sum(o is not TrialOutcome.SKIPPED for o in self.outcomes)

    def count(self, outcome: TrialOutcome) -> int:
        return sum(o is outcome for o in self.outcomes)

    @property
    def met(self) -> bool | None:
        """Whether it met its bar (``bar``) over the trials that ran; None when none did."""
        n, c = self.ran, self.count(TrialOutcome.PASSED)
        if not n:
            return None
        return c == n if self.kind in STRICT_KINDS else c >= 1

    def as_dict(self) -> dict:
        n, c = self.ran, self.count(TrialOutcome.PASSED)
        return {
            "case": self.case,
            "kind": self.kind.value,
            "bar": bar(self.kind),
            "met": self.met,
            "trials": n,
            "passed": c,
            "failed": self.count(TrialOutcome.FAILED),
            "unknown": self.count(TrialOutcome.UNKNOWN),
            "skipped": self.count(TrialOutcome.SKIPPED),
            # n = k: every trial that ran is one of the k.
            "pass_at_k": pass_at_k(n, c, n) == 1.0 if n else None,
            "pass_hat_k": pass_hat_k(n, c, n) == 1.0 if n else None,
            "outcomes": [o.value for o in self.outcomes],
            "verdicts": self.verdicts,
        }


def _rate(part: int, whole: int) -> float | None:
    return round(part / whole, 4) if whole else None


def summarize(cases: Iterable[CaseTrials], k: int) -> dict:
    """The run's results, per suite: each case's trials, pass@k and pass^k; the share of cases at pass@k and
    pass^k and of trials passed; and each judge dimension's passes, fails and unknowns. A case none of whose
    trials ran is listed, and left out of every share."""
    suites: dict[str, list[CaseTrials]] = {}
    for case in cases:
        suites.setdefault(case.suite, []).append(case)
    out: dict = {"k": k, "suites": {}}
    for suite, members in sorted(suites.items()):
        rows = [c.as_dict() for c in sorted(members, key=lambda c: c.case)]
        ran = [r for r in rows if r["trials"]]
        trials = sum(r["trials"] for r in ran)
        dimensions: dict[str, dict[str, int]] = {}
        for row in rows:
            for verdicts in row["verdicts"]:
                for verdict in verdicts:
                    tally = dimensions.setdefault(verdict["dimension"], {"pass": 0, "fail": 0, "unknown": 0})
                    tally[verdict["outcome"]] += 1
        out["suites"][suite] = {
            "cases": len(ran),
            "cases_skipped": len(rows) - len(ran),
            "pass_at_k": _rate(sum(bool(r["pass_at_k"]) for r in ran), len(ran)),
            "pass_hat_k": _rate(sum(bool(r["pass_hat_k"]) for r in ran), len(ran)),
            "cases_short": sum(r["met"] is False for r in ran),
            "trials": trials,
            "trial_pass_rate": _rate(sum(r["passed"] for r in ran), trials),
            "trials_unknown": sum(r["unknown"] for r in ran),
            "dimensions": dict(sorted(dimensions.items())),
            "case_results": rows,
        }
    return out


def _pct(rate: float | None) -> str:
    return "n/a" if rate is None else f"{rate:.0%}"


def render_lines(summary: dict) -> list[str]:
    """The summary as the lines the terminal shows: a line per suite, then each case that didn't pass every trial."""
    k = summary["k"]
    lines = [
        f"k = {k} trial(s) per case; gate, delivery, data_sufficiency, tenant and leak cases need all k (pass^{k}), "
        f"wording cases one (pass@{k}); unknown is never a pass"
    ]
    for suite, s in summary["suites"].items():
        lines.append(
            f"{suite}: {s['cases']} case(s), pass@{k} {_pct(s['pass_at_k'])}, pass^{k} {_pct(s['pass_hat_k'])}, "
            f"trials passed {_pct(s['trial_pass_rate'])} of {s['trials']}, {s['trials_unknown']} unknown"
            + (f", {s['cases_skipped']} skipped" if s["cases_skipped"] else "")
            + (f", {s['cases_short']} short of their bar" if s["cases_short"] else "")
        )
        for row in s["case_results"]:
            if row["trials"] and not row["pass_hat_k"]:
                short = "" if row["met"] else f", short of {row['bar']}"
                lines.append(f"  {row['case']} ({row['kind']}{short}): {' '.join(row['outcomes'])}")
        for name, tally in s["dimensions"].items():
            if tally["fail"] or tally["unknown"]:
                lines.append(f"  judge {name}: {tally['pass']} pass, {tally['fail']} fail, {tally['unknown']} unknown")
    return lines


def _mark(value: bool | None) -> str:
    return "n/a" if value is None else ("yes" if value else "no")


def render_markdown(summary: dict) -> str:
    """The summary as a table per suite, for the workflow run's summary page."""
    k = summary["k"]
    out = [
        f"## Agent evals: {k} trial(s) per case", "",
        f"Gate, delivery, data-sufficiency, tenant and leak cases must pass all {k} trials (pass^{k}); wording cases "
        f"one of them (pass@{k}). Unknown is a judge that couldn't tell: never a pass.", "",
    ]
    for suite, s in summary["suites"].items():
        out += [
            f"### {suite}", "",
            f"pass@{k} {_pct(s['pass_at_k'])} · pass^{k} {_pct(s['pass_hat_k'])} · trials passed "
            f"{_pct(s['trial_pass_rate'])} of {s['trials']} · {s['trials_unknown']} unknown", "",
            f"| Case | Kind | Trials | pass@{k} | pass^{k} | Met its bar |", "|---|---|---|---|---|---|",
        ]
        for row in s["case_results"]:
            out.append(
                f"| `{row['case']}` | {row['kind']} | {' '.join(row['outcomes'])} | {_mark(row['pass_at_k'])} | "
                f"{_mark(row['pass_hat_k'])} | {_mark(row['met'])} |"
            )
        if s["dimensions"]:
            out += ["", "| Judge dimension | Pass | Fail | Unknown |", "|---|---|---|---|"]
            out += [f"| {name} | {t['pass']} | {t['fail']} | {t['unknown']} |" for name, t in s["dimensions"].items()]
        out.append("")
    return "\n".join(out)


def to_json(summary: dict) -> str:
    return json.dumps(summary, indent=2, sort_keys=False, default=str)
