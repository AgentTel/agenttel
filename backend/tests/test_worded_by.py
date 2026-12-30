"""Who wrote what a person reads (models/explanation.py WordedBy) is kept with approval requests and SLO proposals
and given back by the API: rules when the agent's code wrote it, also when the LLM call failed; model when the LLM
worded what the rules decided."""

from __future__ import annotations

import json
import uuid
from unittest.mock import AsyncMock

import pytest

from agenttel_server.agents.error_budget import agent as agent_module
from agenttel_server.agents.registry import agent_registry
from agenttel_server.core.approval import approval_workflow
from agenttel_server.data.storage import storage
from agenttel_server.llm.base import LLMResponse
from agenttel_server.models.explanation import WordedBy
from agenttel_server.models.slo import SloProposal, SloType
from tests.test_freeze_request_closing import (
    SERVICE,
    _agent,
    _cycle,
    _left,
    _no_llm,
    _requests,
    _slo,
)

pytestmark = pytest.mark.asyncio


@pytest.fixture
def registered(monkeypatch, memory_telemetry_store):
    """The Error Budget agent under require-approval, with no LLM, registered so an approval runs through it."""
    monkeypatch.setattr(agent_module, "get_provider_for_scope", _no_llm)
    agent = _agent()
    before = agent_registry.get(agent.id)
    agent_registry.register(agent)
    yield agent
    agent_registry.unregister(agent.id)
    if before is not None:
        agent_registry.register(before)


async def test_an_ask_whose_llm_call_failed_says_the_rules_wrote_it(registered):
    """The LLM call raises (_no_llm): the budgets' own words stand, and the request says so."""
    slo = await _slo()
    await _left(slo, 0.02)
    for _ in range(2):  # freeze_sustained_cycles
        await _cycle(registered)
    [request] = await _requests("pending")
    assert request.worded_by is WordedBy.RULES


async def test_an_ask_the_model_worded_says_the_model_wrote_it(registered, monkeypatch):
    """The model agrees with the budgets' freeze and gives its reasoning: the ask carries its words, and says so."""
    llm = AsyncMock()
    llm.analyze = AsyncMock(return_value=LLMResponse(content=json.dumps({"service_assessments": [{
        "service": SERVICE, "zone": "red", "needs_freeze": True, "can_lift_freeze": False,
        "deployment_recommendation": "freeze", "reasoning": "The model's own reading of the burn.",
    }]}), model="m", usage={"input_tokens": 1, "output_tokens": 1}))
    monkeypatch.setattr(agent_module, "get_provider_for_scope", lambda *_a, **_k: llm)
    slo = await _slo()
    await _left(slo, 0.02)
    for _ in range(2):  # freeze_sustained_cycles
        await _cycle(registered)
    [request] = await _requests("pending")
    assert request.params["reasoning"] == "The model's own reading of the burn."
    assert request.worded_by is WordedBy.MODEL


async def test_an_approval_keeps_who_wrote_its_words():
    made = {}
    for worded_by in (WordedBy.MODEL, WordedBy.RULES, None):
        request = await approval_workflow.create_request(
            agent_id="slo-agent", action_id=str(uuid.uuid4()), action_type="propose_slo", description="Test",
            reasoning="Test", worded_by=worded_by
        )
        made[worded_by] = request.id
    for worded_by, request_id in made.items():
        kept = await storage.get_approval(request_id)
        assert kept.worded_by == worded_by


def _proposal(worded_by: WordedBy | None) -> SloProposal:
    return SloProposal(
        id=str(uuid.uuid4()), agent_id="slo-agent", service_name=SERVICE, operation_name=f"GET /{uuid.uuid4().hex}",
        slo_type=SloType.AVAILABILITY, proposed_target=0.999, reasoning="It held 99.95% for a week.",
        observed_baseline=0.9995, headroom_pct=0.05, worded_by=worded_by,
    )


async def test_an_slo_proposal_keeps_who_wrote_its_reasoning(client):
    made = {by: _proposal(by) for by in (WordedBy.MODEL, WordedBy.RULES, None)}
    for proposal in made.values():
        await storage.save_slo_proposal(proposal)
    for worded_by, proposal in made.items():
        assert (await storage.get_slo_proposal(proposal.id)).worded_by == worded_by
    listed = (await client.get("/api/slos/proposals")).json()["data"]
    shown = {p["id"]: p.get("worded_by") for p in listed}
    assert shown[made[WordedBy.MODEL].id] == "model"
    assert shown[made[WordedBy.RULES].id] == "rules"
    assert shown[made[None].id] is None


async def test_a_proposal_saved_again_keeps_the_newer_words_author():
    proposal = _proposal(WordedBy.MODEL)
    await storage.save_slo_proposal(proposal)
    await storage.save_slo_proposal(proposal.model_copy(update={"worded_by": WordedBy.RULES}))
    assert (await storage.get_slo_proposal(proposal.id)).worded_by is WordedBy.RULES


async def test_the_approvals_api_says_who_wrote_a_request(registered, client):
    slo = await _slo()
    await _left(slo, 0.02)
    for _ in range(2):  # freeze_sustained_cycles
        await _cycle(registered)
    [request] = await _requests("pending")
    approvals = (await client.get("/api/approvals")).json()["data"]
    assert next(a for a in approvals if a["id"] == request.id)["worded_by"] == "rules"
