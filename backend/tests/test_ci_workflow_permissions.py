"""The GitHub workflows run with a read-only token unless a job asks for more, and put no input in a shell line.

A workflow with no ``permissions`` gets the repository's default token, which can be read-write. A dispatch
input written into ``run:`` as ``${{ inputs.x }}`` is pasted into the script before the shell reads it, so a
quote in it runs as a command, with the job's secrets in its environment: inputs go through ``env``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

WORKFLOWS = sorted((Path(__file__).parents[2] / ".github" / "workflows").glob("*.yml"))


def test_there_are_workflows_to_check():
    assert {w.name for w in WORKFLOWS} >= {"ci.yml", "evals.yml"}


@pytest.mark.parametrize("workflow", WORKFLOWS, ids=lambda w: w.name)
def test_the_token_is_read_only_by_default(workflow):
    assert yaml.safe_load(workflow.read_text()).get("permissions") == {"contents": "read"}


@pytest.mark.parametrize("workflow", WORKFLOWS, ids=lambda w: w.name)
def test_no_input_or_event_text_is_pasted_into_a_shell_line(workflow):
    jobs = yaml.safe_load(workflow.read_text())["jobs"]
    for name, job in jobs.items():
        for step in job.get("steps", []):
            run = step.get("run", "")
            pasted = re.findall(r"\$\{\{\s*(inputs\.|github\.event\.)[^}]*\}\}", run)
            assert not pasted, f"{workflow.name} {name}: {step.get('name')}"
