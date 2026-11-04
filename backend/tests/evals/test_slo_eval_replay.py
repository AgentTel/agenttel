"""The SLO proposal eval's sibling scenario, replayed offline.

The eval's own scenario, fixtures and structural grading, with a scripted model behind the real
resilient provider in place of a real one. It answers the proposals in each shape a model has answered
in: the array the prompt asks for (as the real model did), the object the schema also reads, the array
in a code fence, JSON cut off part way, an object under another key, and one proposal not in a list. The
submit decision comes as the object its prompt asks for, or as a bare array, which it doesn't read.

Whatever the shape, the agent proposes what the scenario expects: /logout's availability and latency,
and /login's latency, which /login's availability SLO doesn't cover. Never a second availability SLO
for /login, though the scripted model offers one. An answer that parses is the model's; one that
doesn't leaves the heuristics, which propose the same, and the eval's guard fails that case: it
measured the rules, not the model.
"""

from __future__ import annotations

import json
import logging

import pytest

from agenttel_server.agents.slo import SloAgent
from agenttel_server.agents.slo.prompts import SLO_BUDGET_ANALYSIS_PROMPT, SLO_DECISION_PROMPT
from agenttel_server.config import settings
from agenttel_server.platform.llm import base as llm_base
from agenttel_server.platform.llm.base import LLMProvider, LLMResponse
from agenttel_server.platform.llm.resilience import ResilientLLMProvider
from tests.evals.conftest import LlmWatch, load_scenarios
from tests.evals.grading import grade_structure

SCENARIO = next(s for s in load_scenarios("slo_proposals.yaml") if s["id"] == "sibling_operation_with_existing_slo")

# In every proposal the scripted model writes: a proposal that has it is the model's, not the heuristics'.
_MODEL_SAID = "Consistent with the existing POST /api/login SLO."

# How the scripted model answers: (the proposals, the submit decision).
SHAPES = {
    "array": ("array", "object"),
    "object": ("object", "object"),
    "fenced array": ("fenced array", "object"),
    "cut off": ("cut off", "object"),
    "under another key": ("under another key", "object"),
    "one proposal, not in a list": ("one proposal", "object"),
    "decision as an array": ("array", "array"),
}
_READ = {"array", "object", "fenced array"}  # the proposals' shapes SloReasonResponse reads


class ScriptedModel(LLMProvider):
    """Answers the SLO agent's two questions in ``shapes``: proposals for every operation it's shown,
    both types, more than it was asked (as a model can), then every one of them to submit."""

    def __init__(self) -> None:
        self.shapes = SHAPES["array"]

    async def complete(self, system_prompt, user_message, max_tokens=2048, temperature=0.3, json_mode=False):
        raise AssertionError("the SLO agent asks through analyze()")

    async def analyze(self, system_prompt, data, question, max_tokens=2048):
        proposals_shape, decision_shape = self.shapes
        if question == SLO_BUDGET_ANALYSIS_PROMPT:
            items = [
                {
                    "service": op["service"], "operation": op["operation"], "type": slo_type,
                    "target": 0.999 if slo_type == "availability" else round(float(op["latency_p99_ms"]) * 1.3),
                    "baseline": 1 - float(op["error_rate"]) if slo_type == "availability" else float(op["latency_p99_ms"]),
                    "headroom_pct": 10.0, "reasoning": _MODEL_SAID, "confidence": 0.8,
                }
                for op in data["operations"]
                for slo_type in ("availability", "latency")
            ]
            text = {
                "array": json.dumps(items),
                "object": json.dumps({"proposals": items}),
                "fenced array": f"```json\n{json.dumps(items)}\n```",
                "cut off": json.dumps(items)[: len(json.dumps(items)) // 2],
                "under another key": json.dumps({"result": items}),
                "one proposal": json.dumps(items[0]),
            }[proposals_shape]
        elif question == SLO_DECISION_PROMPT:
            indexes = list(range(len(data["proposals"])))
            text = json.dumps(
                {"submit_proposals": indexes, "skip_proposals": [], "budget_alerts": []}
                if decision_shape == "object" else indexes
            )
        else:
            raise AssertionError(f"not a question the SLO agent asks: {question[:60]}")
        return LLMResponse(content=text, model="scripted", usage={"input_tokens": 1, "output_tokens": 1})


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


@pytest.mark.parametrize("shape", list(SHAPES))
async def test_the_sibling_scenario_gets_what_it_expects_whatever_shape_the_model_answers_in(
    shape, scripted_model, fail_if_llm_failed, seed_scenario, setup_storage, caplog,
):
    scripted_model.shapes = SHAPES[shape]
    proposals_read, decision_read = SHAPES[shape][0] in _READ, SHAPES[shape][1] == "object"
    await seed_scenario(SCENARIO)
    caplog.set_level(logging.WARNING, logger="agenttel_server.agents.llm_helpers")

    agent = SloAgent()
    analysis = await agent.reason(await agent.observe())
    proposals = [a for a in await agent.decide(analysis) if a.action_type == "propose_slo"]

    grade_structure(SCENARIO, proposals)
    unparsed = [r.getMessage() for r in caplog.records if r.name == "agenttel_server.agents.llm_helpers"]
    from_model = [_MODEL_SAID in str(p.params["reasoning"]) for p in proposals]
    if proposals_read:
        assert all(from_model), "the proposals are the model's, not the heuristics'"
    else:
        assert not any(from_model), "an answer the schema doesn't read leaves the heuristics"
    if proposals_read and decision_read:
        assert unparsed == [], "an answer in a shape its prompt asks for is read without a failure"
        fail_if_llm_failed.check()
    else:
        assert unparsed, "an answer the schema doesn't read says so"
        with pytest.raises(pytest.fail.Exception, match="answer didn't parse"):
            fail_if_llm_failed.check()
