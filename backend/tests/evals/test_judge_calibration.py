"""The model judge, against people's labels: how often its verdicts agree with theirs.

Reads every labelled case in ``tests/evals/judge_labels/*.jsonl`` (the format is in ``judges.py``),
judges each with ``ModelJudge`` and reports agreement per dimension (in the output and
``results/judge_calibration.json``), with false passes (a pass on what
a person failed) apart. No labels ship yet, so it skips: they have to come from people reading the
agents' real words, not be made up.

It reports and fails nothing on a low agreement: what agreement a judge needs before its scores are
trusted is a decision for when there are labels. A false pass is the number to watch.

Run:
    pytest tests/evals/test_judge_calibration.py -m eval -v -s
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tests.evals.judges import LABELS_DIR, ModelJudge, agreement, load_labels
from tests.evals.trial_hooks import DEFAULT_RESULTS_DIR, RESULTS_DIR_ENV


@pytest.mark.eval
async def test_the_judge_against_peoples_labels(fail_if_llm_failed):
    labelled = load_labels()
    if not labelled:
        pytest.skip(f"No labelled cases in {LABELS_DIR}: the judge can't be calibrated until people label some")
    fail_if_llm_failed.agent_done()  # no agent here: every call is the judge's
    judge = ModelJudge()
    pairs = [(case, await judge.judge(case.as_dimension(), case.as_case())) for case in labelled]
    report = json.dumps(agreement(pairs), indent=2)
    print(report)
    results = Path(os.environ.get(RESULTS_DIR_ENV) or DEFAULT_RESULTS_DIR)
    results.mkdir(parents=True, exist_ok=True)
    (results / "judge_calibration.json").write_text(report + "\n")
