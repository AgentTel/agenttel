"""Judges that read an agent's words, one dimension at a time, and may say they can't tell.

The structural graders (``grading.py``) check what code can: counts, targets, the budgets' decisions, how
a reasoning opens. What prose argues needs a reader. Following Anthropic's "Demystifying evals for AI
agents", each thing a judge reads for is its own ``Dimension`` with its own rubric, judged by its own call,
and the judge has a way out:

    Dimension(name, rubric) ──▶ Judge.judge(dimension, case) ──▶ Verdict(pass | fail | unknown, reason)

Unknown is the judge saying it couldn't tell: the reply was missing, wasn't the JSON asked for, gave no
reason, or the judge said the case is outside its rubric. It's reported on its own (``trials``), and never
counted as a pass. ``judgement`` turns a case's verdicts into its outcome against a threshold: the share of
dimensions that must pass.

``ModelJudge`` asks a real model, so it runs only inside a test marked ``eval`` (the eval conftest opens
``model_calls_allowed`` for those alone; anywhere else it raises before any call). Offline tests judge with
a scripted reply instead, through the same ``parse_verdict``.

The judge's model is the agent's (``get_provider``) unless one is passed, which biases it toward the
agent's own words. Pick a different model, and calibrate it against people's labels, before reading its
scores as a quality claim. Calibration: put labelled cases, one JSON object a line, in
``tests/evals/judge_labels/*.jsonl`` (``LabelledCase``: ``dimension``, ``rubric``, ``scenario``,
``agent_input``, ``agent_output``, ``label`` "pass" or "fail" as a person judged it, ``labelled_by``,
optionally ``note``); ``test_judge_calibration.py`` (marked eval) judges each and reports ``agreement``.
No labels ship yet: they have to come from people.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Protocol

LABELS_DIR = Path(__file__).parent / "judge_labels"


class Outcome(str, Enum):
    PASS = "pass"
    FAIL = "fail"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Dimension:
    """One thing a judge reads for. ``rubric`` says what passes; anything it says fails, fails."""

    name: str
    rubric: str


@dataclass(frozen=True)
class JudgeCase:
    """What the judge reads: the scenario, what the agent was given, and what it wrote."""

    scenario: str
    agent_input: Any
    agent_output: Any

    def as_data(self) -> dict[str, object]:
        return {"scenario": self.scenario, "agent_input": self.agent_input, "agent_output": self.agent_output}


@dataclass(frozen=True)
class Verdict:
    dimension: str
    outcome: Outcome
    reason: str
    subject: str = ""  # what was judged, where a case judges several (a service's words)

    def as_dict(self) -> dict[str, str]:
        out = {"dimension": self.dimension, "outcome": self.outcome.value, "reason": self.reason}
        if self.subject:
            out["subject"] = self.subject
        return out


class Judge(Protocol):
    async def judge(self, dimension: Dimension, case: JudgeCase) -> Verdict: ...


class UnknownVerdictError(AssertionError):
    """A case's checks passed but a judge couldn't tell on enough dimensions to pass it: the trial is unknown."""


JUDGE_SYSTEM = (
    "You judge one dimension of an AI agent's output against its rubric, and nothing else. "
    "Read the rubric literally. Answer pass only when the output clearly meets it, fail when it clearly "
    "doesn't, and unknown when you can't tell: the output is missing or unreadable, the data doesn't show "
    "enough, or the question falls outside the rubric. Never guess."
)

_JUDGE_QUESTION = """Dimension: {name}

Rubric: {rubric}

Judge the agent_output in the data against this rubric alone. Return ONLY a JSON object, no markdown:
{{"verdict": "pass" | "fail" | "unknown", "reason": "<one or two sentences, at most 50 words, quoting the words that decided it>"}}"""


def judge_question(dimension: Dimension) -> str:
    """The question a model judge is asked for ``dimension``; the case goes with it as data."""
    return _JUDGE_QUESTION.format(name=dimension.name, rubric=dimension.rubric)


def _strip_fence(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else ""
        text = text.rstrip()
        if text.endswith("```"):
            text = text[:-3]
    return text.strip()


def parse_verdict(dimension: Dimension, raw: str | None, subject: str = "") -> Verdict:
    """A judge's reply as its verdict: the JSON object ``judge_question`` asks for, in a code fence or not.
    Anything else, a verdict other than pass, fail or unknown, or one with no reason, is unknown: a judge
    that won't say why hasn't followed its rubric."""

    def unknown(why: str) -> Verdict:
        return Verdict(dimension.name, Outcome.UNKNOWN, why, subject)

    if raw is None or not raw.strip():
        return unknown("the judge gave no reply")
    try:
        reply = json.loads(_strip_fence(raw))
    except json.JSONDecodeError:
        return unknown(f"the judge's reply isn't JSON: {raw.strip()[:200]!r}")
    if not isinstance(reply, dict):
        return unknown(f"the judge's reply isn't a JSON object: {raw.strip()[:200]!r}")
    verdict, reason = reply.get("verdict"), reply.get("reason")
    if not isinstance(verdict, str) or verdict.strip().lower() not in {o.value for o in Outcome}:
        return unknown(f"the judge's verdict isn't pass, fail or unknown: {verdict!r}")
    if not isinstance(reason, str) or not reason.strip():
        return unknown(f"the judge said {verdict.strip().lower()} but gave no reason")
    return Verdict(dimension.name, Outcome(verdict.strip().lower()), reason.strip(), subject)


# Open only inside a test marked eval (the eval conftest): a model judge spends money.
_model_calls_allowed = False


@contextmanager
def model_calls_allowed() -> Iterator[None]:
    global _model_calls_allowed
    before, _model_calls_allowed = _model_calls_allowed, True
    try:
        yield
    finally:
        _model_calls_allowed = before


class ModelJudge:
    """A judge that asks a model, one call per dimension. The case goes as data (``analyze`` marks it
    untrusted, never instructions: it holds the agent's own words). A call that fails is unknown, with
    the error's type and never its text, which can echo a key."""

    def __init__(self, provider: Any = None, max_tokens: int = 1024) -> None:
        self._provider = provider
        self._max_tokens = max_tokens

    async def judge(self, dimension: Dimension, case: JudgeCase) -> Verdict:
        if not _model_calls_allowed:
            raise RuntimeError("The model judge calls a real model: it runs only in tests marked eval")
        provider = self._provider
        if provider is None:
            from agenttel_server.platform.llm.base import get_provider

            provider = get_provider()
        try:
            response = await provider.analyze(
                system_prompt=JUDGE_SYSTEM, data=case.as_data(), question=judge_question(dimension), max_tokens=self._max_tokens,
            )
        except Exception as exc:
            return Verdict(dimension.name, Outcome.UNKNOWN, f"the judge's call failed ({type(exc).__name__})")
        return parse_verdict(dimension, getattr(response, "content", None))


async def judge_all(judge: Judge, dimensions: Iterable[Dimension], case: JudgeCase, subject: str = "") -> list[Verdict]:
    """Each dimension judged on its own, one after another, each verdict marked with ``subject``."""
    verdicts = []
    for dimension in dimensions:
        verdict = await judge.judge(dimension, case)
        verdicts.append(Verdict(verdict.dimension, verdict.outcome, verdict.reason, subject or verdict.subject))
    return verdicts


def judgement(verdicts: Sequence[Verdict], threshold: float = 1.0) -> Outcome:
    """A case's outcome from its verdicts: pass when at least ``threshold`` of them passed; fail when they
    couldn't reach it even if every unknown had passed; unknown otherwise, when only the unknowns stand
    between it and a pass. No verdicts is a pass: nothing was asked."""
    if not 0 < threshold <= 1:
        raise ValueError(f"threshold must be above 0 and at most 1, not {threshold}")
    if not verdicts:
        return Outcome.PASS
    total = len(verdicts)
    passed = sum(v.outcome is Outcome.PASS for v in verdicts)
    unknown = sum(v.outcome is Outcome.UNKNOWN for v in verdicts)
    if passed / total >= threshold:
        return Outcome.PASS
    if (passed + unknown) / total < threshold:
        return Outcome.FAIL
    return Outcome.UNKNOWN


def _describe(verdicts: Iterable[Verdict], outcome: Outcome) -> str:
    return " | ".join(
        f"{v.subject + ': ' if v.subject else ''}{v.dimension}: {v.reason}" for v in verdicts if v.outcome is outcome
    )


def assert_judgement(sid: str, verdicts: Sequence[Verdict], threshold: float = 1.0) -> None:
    """Fail the case on its verdicts (``judgement``): an AssertionError for a fail, ``UnknownVerdictError`` when only
    unknowns stand in the way, which the trial records as unknown, not failed."""
    outcome = judgement(verdicts, threshold)
    passed = sum(v.outcome is Outcome.PASS for v in verdicts)
    share = f"{passed} of {len(verdicts)} judged dimension(s) passed, {threshold:.0%} needed"
    if outcome is Outcome.FAIL:
        raise AssertionError(f"[{sid}] {share}. Failed: {_describe(verdicts, Outcome.FAIL)}"
                             + (f". Couldn't tell: {_describe(verdicts, Outcome.UNKNOWN)}" if any(v.outcome is Outcome.UNKNOWN for v in verdicts) else ""))
    if outcome is Outcome.UNKNOWN:
        raise UnknownVerdictError(f"[{sid}] {share}; the judge couldn't tell: {_describe(verdicts, Outcome.UNKNOWN)}")


# ---------------------------------------------------------------------------
# Calibration against people's labels
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LabelledCase:
    """A case a person judged on one dimension: what a judge's verdicts are checked against."""

    dimension: str
    rubric: str
    scenario: str
    agent_input: Any
    agent_output: Any
    label: Outcome  # pass or fail, as the person judged it
    labelled_by: str
    note: str = ""
    source: str = field(default="", compare=False)  # file:line it was read from

    def as_dimension(self) -> Dimension:
        return Dimension(self.dimension, self.rubric)

    def as_case(self) -> JudgeCase:
        return JudgeCase(self.scenario, self.agent_input, self.agent_output)


_LABEL_FIELDS = ("dimension", "rubric", "scenario", "agent_input", "agent_output", "label", "labelled_by")


def load_labels(directory: Path = LABELS_DIR) -> list[LabelledCase]:
    """Every labelled case in ``directory``'s ``*.jsonl`` files, one JSON object a line (blank lines and lines
    starting ``//`` aside). A line missing a field, or labelled other than pass or fail, raises: a label
    that doesn't read is no label."""
    cases: list[LabelledCase] = []
    for path in sorted(directory.glob("*.jsonl")) if directory.is_dir() else []:
        for number, line in enumerate(path.read_text().splitlines(), 1):
            if not line.strip() or line.lstrip().startswith("//"):
                continue
            where = f"{path.name}:{number}"
            row = json.loads(line)
            missing = [f for f in _LABEL_FIELDS if f not in row]
            if missing:
                raise ValueError(f"{where}: missing {', '.join(missing)}")
            if row["label"] not in (Outcome.PASS.value, Outcome.FAIL.value):
                raise ValueError(f"{where}: label must be pass or fail, not {row['label']!r}")
            cases.append(LabelledCase(
                dimension=row["dimension"], rubric=row["rubric"], scenario=row["scenario"],
                agent_input=row["agent_input"], agent_output=row["agent_output"], label=Outcome(row["label"]),
                labelled_by=row["labelled_by"], note=row.get("note", ""), source=where,
            ))
    return cases


def agreement(pairs: Iterable[tuple[LabelledCase, Verdict]]) -> dict:
    """How a judge's verdicts compare with people's labels, per dimension and overall: agreed, disagreed,
    unknown (the judge couldn't tell), the share agreed of those it judged, and false passes (a pass on
    what a person failed: the error that lets bad words through)."""

    def tally() -> dict:
        return {"labelled": 0, "agreed": 0, "disagreed": 0, "unknown": 0, "false_pass": 0, "false_fail": 0}

    overall: dict = tally()
    per: dict[str, dict] = {}
    for case, verdict in pairs:
        for t in (overall, per.setdefault(case.dimension, tally())):
            t["labelled"] += 1
            if verdict.outcome is Outcome.UNKNOWN:
                t["unknown"] += 1
            elif verdict.outcome is case.label:
                t["agreed"] += 1
            else:
                t["disagreed"] += 1
                t["false_pass" if verdict.outcome is Outcome.PASS else "false_fail"] += 1
    for t in (overall, *per.values()):
        judged = t["agreed"] + t["disagreed"]
        t["agreement"] = round(t["agreed"] / judged, 4) if judged else None
    return {"overall": overall, "dimensions": dict(sorted(per.items()))}


def verdicts_as_dicts(verdicts: Iterable[Verdict]) -> list[dict[str, str]]:
    return [v.as_dict() for v in verdicts]

