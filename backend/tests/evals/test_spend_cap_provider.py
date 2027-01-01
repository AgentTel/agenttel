"""The run's spend cap counts a model call made through the provider wrapper agents get, offline.

``test_trials.py`` checks the cap by calling ``usage_tracker.record_llm_usage`` directly. Here each case calls
``analyze`` on a ``ResilientLLMProvider`` over a scripted provider that answers with 1,000,000 input tokens on a
priced model, so the cap sees the call only if the wrapper's usage record reaches the counter, as a real eval's
calls do. No model, no database and no network: the usage row goes to a list.
"""

from __future__ import annotations

import json

import pytest

from tests.evals.test_trials import _run


@pytest.fixture(autouse=True)
def fail_if_llm_failed():
    """No agent and no model here (the eval conftest's guard needs a provider): nothing to watch."""
    yield None


_CALLS = """
import asyncio

import pytest

from agenttel_server.platform.llm import usage_tracker
from agenttel_server.platform.llm.base import LLMProvider, LLMResponse
from agenttel_server.platform.llm.resilience import ResilientLLMProvider
from agenttel_server.platform.storage import storage

ROWS = []
# The recorder before any test's fixtures run: eval_spend swaps in its counter for an eval test's duration
RECORDER = usage_tracker.record_llm_usage


class _Rows:
    # No database here: record_llm_usage (the real one) works out the row, and it lands in a list.
    async def save_llm_usage(self, row):
        ROWS.append(row)


@pytest.fixture(autouse=True)
def usage_rows():
    ROWS.clear()
    before = object.__getattribute__(storage, "_backend")
    storage.set_backend(_Rows())
    yield ROWS
    storage.set_backend(before)


class Priced(LLMProvider):
    async def complete(self, system_prompt, user_message, max_tokens=2048, temperature=0.3, json_mode=False):
        raise AssertionError("the case asks through analyze()")

    async def analyze(self, system_prompt, data, question, max_tokens=2048):
        return LLMResponse(
            content="{}", model="claude-opus-5-5", usage={"input_tokens": 1_000_000, "output_tokens": 0},
        )


def one_call():
    async def call():
        await ResilientLLMProvider(Priced()).analyze("system", {"n": 1}, "question")
        # The wrapper writes the usage row in a task of its own: let it finish
        await asyncio.gather(*(t for t in asyncio.all_tasks() if t is not asyncio.current_task()))

    asyncio.run(call())
    assert len(ROWS) == 1 and ROWS[0]["cost_usd"] > 0, ROWS


@pytest.mark.eval
@pytest.mark.parametrize("case", ["a", "b", "c"])
def test_calls_the_model(case, eval_trial):
    one_call()


def test_calls_the_model_outside_an_eval(eval_trial):
    assert usage_tracker.record_llm_usage is RECORDER  # nothing counts this test's call
    one_call()
"""

_NO_KEY = {"LLM_API_KEY": ""}


def test_a_call_through_the_provider_is_counted_against_the_cap(tmp_path):
    run = _run(tmp_path, "eval", "1", _CALLS, {**_NO_KEY, "EVAL_RUN_CAP_USD": "0.01"})
    out = run.stdout + run.stderr
    assert run.returncode == 1, out
    assert "1 passed, 2 skipped" in out and "stopped at the cap" in out, out
    summary = json.loads((tmp_path / "results" / "trials.json").read_text())
    assert summary["capped"] is True
    assert summary["spent_usd"] > 0


def test_a_call_outside_an_eval_test_is_never_counted(tmp_path):
    run = _run(tmp_path, "not eval", "1", _CALLS, {**_NO_KEY, "EVAL_RUN_CAP_USD": "0.01"})
    out = run.stdout + run.stderr
    assert run.returncode == 0 and "1 passed" in out, out
    assert "stopped at the cap" not in out
    assert not (tmp_path / "results").exists()
