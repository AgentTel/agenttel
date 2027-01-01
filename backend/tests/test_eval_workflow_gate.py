"""The eval workflow's gate decides whether a run may spend, and it is run here for real, in bash.

``evals.yml``'s ``gate`` job reads whether the repository has the key and a cap, and what started the run, and
says whether the eval job runs, with how many trials and which cap. Its ``decide`` step's script runs here as
GitHub runs a step with no ``shell:`` (``bash -e <file>``), with the environment each trigger gives it and a
stand-in ``gh`` that prints a pull request's files and logs each call. No network and no secret.
"""

from __future__ import annotations

import os
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "evals.yml"
REPO = "owner/repo"
AGENT_FILE = "backend/agenttel_server/agents/slo/prompts.py"


def _workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text())


def _on(workflow: dict) -> dict:
    """The triggers: PyYAML reads the ``on:`` key as True."""
    return workflow.get("on", workflow.get(True))


def _decide_step() -> dict:
    (step,) = [s for s in _workflow()["jobs"]["gate"]["steps"] if s.get("id") == "decide"]
    return step


@dataclass
class Decision:
    returncode: int
    outputs: dict[str, str]
    summary: str
    gh_calls: list[str]
    out: str

    @property
    def runs(self) -> bool:
        return self.outputs.get("run") == "true"


def _decide(
    tmp_path: Path, event: str, *, key: bool = True, cap: str = "", action: str = "", label: str = "",
    draft: bool = False, labelled: bool = False, fork: bool = False, trials: str = "", files: tuple[str, ...] = (),
) -> Decision:
    """Run the decide step for one trigger, with the values GitHub's expressions give it."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    step = _decide_step()
    script = tmp_path / "decide.sh"
    script.write_text(step["run"])
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text('#!/bin/sh\necho "$*" >> "$GH_LOG"\ncat "$GH_FILES"\n')
    gh.chmod(gh.stat().st_mode | stat.S_IXUSR)
    (tmp_path / "files.txt").write_text("".join(f"{f}\n" for f in files))
    output, summary, gh_log = tmp_path / "output", tmp_path / "summary", tmp_path / "gh.log"
    output.touch()
    summary.touch()
    pull_request = event == "pull_request"
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "GITHUB_OUTPUT": str(output),
        "GITHUB_STEP_SUMMARY": str(summary),
        "GH_LOG": str(gh_log),
        "GH_FILES": str(tmp_path / "files.txt"),
        "EVAL_PATHS": step["env"]["EVAL_PATHS"],
        "HAS_KEY": "true" if key else "false",
        "CAP": cap,
        "EVENT": event,
        "ACTION": action,
        "LABEL": label,
        "DRAFT": ("true" if draft else "false") if pull_request else "",
        "LABELLED": "true" if labelled else "false",
        "HEAD_REPO": ("someone/repo" if fork else REPO) if pull_request else "",
        "REPO": REPO,
        "PR": "7" if pull_request else "",
        "MANUAL_TRIALS": trials,
        "GH_TOKEN": "not-a-token",
    }
    run = subprocess.run(["bash", "-e", str(script)], env=env, capture_output=True, text=True, timeout=30)
    outputs = dict(line.split("=", 1) for line in output.read_text().splitlines() if "=" in line)
    calls = gh_log.read_text().splitlines() if gh_log.exists() else []
    return Decision(run.returncode, outputs, summary.read_text(), calls, run.stdout + run.stderr)


def _runs(decision: Decision, trials: str, cap: str) -> None:
    assert decision.returncode == 0, decision.out
    assert decision.runs, decision.out
    assert (decision.outputs["trials"], decision.outputs["cap"]) == (trials, cap), decision.outputs


def _skips(decision: Decision) -> None:
    assert decision.returncode == 0, decision.out
    assert decision.outputs.get("run") == "false", decision.outputs
    assert "trials" not in decision.outputs and "cap" not in decision.outputs


def test_the_weekly_run_waits_for_a_key_and_a_cap(tmp_path):
    _runs(_decide(tmp_path / "both", "schedule", cap="5"), "3", "5")
    no_cap = _decide(tmp_path / "no_cap", "schedule")
    _skips(no_cap)
    assert "EVAL_RUN_CAP_USD" in no_cap.summary
    _skips(_decide(tmp_path / "no_key", "schedule", key=False, cap="5"))


def test_a_run_by_hand_needs_the_key_and_takes_its_trials(tmp_path):
    no_key = _decide(tmp_path / "no_key", "workflow_dispatch", key=False, cap="5", trials="3")
    assert no_key.returncode == 1 and not no_key.runs, no_key.out
    _runs(_decide(tmp_path / "one", "workflow_dispatch", trials="1"), "1", "")
    _runs(_decide(tmp_path / "default", "workflow_dispatch", cap="5"), "3", "5")


@pytest.mark.parametrize(("action", "label"), [
    ("opened", ""), ("synchronize", ""), ("reopened", ""), ("ready_for_review", ""), ("labeled", "run-evals"),
])
def test_a_fork_pull_request_never_runs_and_never_asks_for_its_files(tmp_path, action, label):
    for labelled in (False, True):
        decision = _decide(
            tmp_path / str(labelled), "pull_request", cap="5", action=action, label=label, labelled=labelled,
            fork=True, files=(AGENT_FILE,),
        )
        _skips(decision)
        assert decision.gh_calls == []


def test_only_the_run_evals_label_starts_a_run_on_a_label(tmp_path):
    other = _decide(tmp_path / "other", "pull_request", cap="5", action="labeled", label="bug", files=(AGENT_FILE,))
    _skips(other)
    assert other.summary == ""
    _runs(_decide(tmp_path / "capped", "pull_request", cap="5", action="labeled", label="run-evals"), "3", "5")
    _runs(_decide(tmp_path / "uncapped", "pull_request", action="labeled", label="run-evals"), "3", "")
    no_key = _decide(tmp_path / "no_key", "pull_request", key=False, cap="5", action="labeled", label="run-evals")
    assert no_key.returncode == 1 and not no_key.runs, no_key.out


def test_a_push_runs_the_evals_only_when_it_changes_what_they_cover_and_a_cap_is_set(tmp_path):
    pushed = _decide(tmp_path / "agent", "pull_request", cap="5", action="synchronize", files=(AGENT_FILE, "README.md"))
    _runs(pushed, "3", "5")
    assert len(pushed.gh_calls) == 1 and f"repos/{REPO}/pulls/7/files" in pushed.gh_calls[0]
    _skips(_decide(
        tmp_path / "elsewhere", "pull_request", cap="5", action="synchronize",
        files=("frontend/src/App.tsx", "README.md"),
    ))
    no_cap = _decide(tmp_path / "no_cap", "pull_request", action="synchronize", files=(AGENT_FILE,))
    _skips(no_cap)
    assert "EVAL_RUN_CAP_USD" in no_cap.summary
    no_key = _decide(tmp_path / "no_key", "pull_request", key=False, cap="5", action="synchronize", files=(AGENT_FILE,))
    _skips(no_key)
    assert no_key.gh_calls == []
    _skips(_decide(tmp_path / "draft", "pull_request", cap="5", action="synchronize", draft=True, files=(AGENT_FILE,)))
    _skips(_decide(
        tmp_path / "opened_labelled", "pull_request", cap="5", action="opened", labelled=True, files=(AGENT_FILE,),
    ))


@pytest.mark.parametrize(("path", "covered"), [
    ("backend/agenttel_server/agents/slo/prompts.py", True),
    ("backend/agenttel_server/agents/error_budget/agent.py", True),
    ("backend/agenttel_server/agents/base.py", True),
    ("backend/agenttel_server/agents/llm_helpers.py", True),
    ("backend/agenttel_server/agents/schemas.py", True),
    ("backend/agenttel_server/platform/llm/anthropic.py", True),
    ("backend/tests/evals/trials.py", True),
    (".github/workflows/evals.yml", True),
    ("backend/agenttel_server/agents/custom/agent.py", False),
    ("backend/agenttel_server/agents/base_helpers.py", False),  # a near-miss name, not a real file
    ("backend/agenttel_server/platform/slo/reads.py", False),
    ("frontend/src/App.tsx", False),
])
def test_eval_paths_cover_the_built_in_agents_their_schemas_the_providers_and_the_evals(tmp_path, path, covered):
    assert (ROOT / path).exists() is (not path.endswith("base_helpers.py")), path
    decision = _decide(tmp_path, "pull_request", cap="5", action="synchronize", files=(path,))
    assert decision.returncode == 0, decision.out
    assert decision.runs is covered, decision.summary


def test_the_eval_job_takes_its_trials_and_cap_from_the_gate_and_never_runs_a_fork():
    jobs = _workflow()["jobs"]
    gate, evals = jobs["gate"], jobs["agent-evals"]
    assert gate["outputs"] == {
        "run": "${{ steps.decide.outputs.run }}",
        "trials": "${{ steps.decide.outputs.trials }}",
        "cap": "${{ steps.decide.outputs.cap }}",
    }
    assert evals["needs"] == "gate"
    condition = " ".join(evals["if"].split())
    assert "needs.gate.outputs.run == 'true' &&" in condition
    assert "github.event.pull_request.head.repo.full_name == github.repository" in condition
    (run,) = [s for s in evals["steps"] if "pytest tests/evals/" in s.get("run", "")]
    assert run["env"]["EVAL_TRIALS"] == "${{ needs.gate.outputs.trials }}"
    assert run["env"]["EVAL_RUN_CAP_USD"] == "${{ needs.gate.outputs.cap }}"


def test_the_workflow_never_runs_on_pull_request_target():
    # The parsed triggers, not the text: the header comment itself names pull_request_target.
    assert set(_on(_workflow())) == {"workflow_dispatch", "pull_request", "schedule"}
    gate = _workflow()["jobs"]["gate"]
    envs = [gate.get("env", {})] + [step.get("env", {}) for step in gate["steps"]]
    secrets = [str(value) for env in envs for value in env.values() if "secrets." in str(value)]
    # Whether the key is set, never the key: the gate job doesn't hold it
    assert secrets == ["${{ secrets.LLM_API_KEY != '' }}"]
