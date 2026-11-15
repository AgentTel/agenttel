"""The Error Budget agent's rows that quote a budget name the SLO whose budget it is.

    a service's budget ──▶ its tightest SLO's (summarize) ──▶ a warning, a freeze and a lift by itself quote it
        └─▶ their params carry that SLO's slo_id, and so does every row of theirs: an SLO's drill-down
            reads input_data.slo_id and leaves out a row that names another SLO
    a freeze request closed ──▶ its close's rows name the SLO the request named (close_freeze_requests),
                                whether its budget recovered or an SLO's edit closed it
    a deploy's warning ──▶ the deploy and the service's burn, no one SLO's ──▶ names none
    a lift it asks a person about ──▶ its rows quote no budget ──▶ names none

The SLO with the least budget left is made first or second (``tight_first``), so a row naming whichever
SLO the store lists first doesn't pass.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from agenttel_server.agents.error_budget import agent as agent_module
from agenttel_server.agents.error_budget.agent import ErrorBudgetAgent
from agenttel_server.agents.registry import agent_registry
from agenttel_server.data.storage import storage
from agenttel_server.llm.base import LLMResponse
from agenttel_server.models.approval import ApprovalDecision
from agenttel_server.models.audit import AuditEntry, AuditQuery
from agenttel_server.models.slo import SloBudget, SloDefinition
from agenttel_server.models.telemetry_store import SliSet
from agenttel_server.platform.approval import approval_workflow
from tests.test_freeze_request_closing import (
    SERVICE,
    _agent,
    _cycle,
    _freeze_request,
    _left,
    _no_llm,
    _requests,
    _slo,
)

either_order = pytest.mark.parametrize("tight_first", [True, False], ids=["tight-first", "tight-second"])


@pytest.fixture(autouse=True)
def no_llm(monkeypatch, memory_telemetry_store):
    monkeypatch.setattr(agent_module, "get_provider_for_scope", _no_llm)


@pytest.fixture
def registered():
    """The agent under the default policy, registered as at startup, so a person's approval runs through it."""
    agent = _agent()
    before = agent_registry.get(agent.id)
    agent_registry.register(agent)
    yield agent
    agent_registry.unregister(agent.id)
    if before is not None:
        agent_registry.register(before)


async def _two(tight_first: bool, tight_left: float, loose_left: float) -> tuple[SloDefinition, SloDefinition]:
    """Two SLOs of the service, the one with the least left made first or second: (it, the other)."""
    first, second = await _slo(), await _slo()
    tight, loose = (first, second) if tight_first else (second, first)
    await _left(tight, tight_left)
    await _left(loose, loose_left)
    return tight, loose


async def _rows(action_type: str) -> list[AuditEntry]:
    return (await storage.query_audit_entries(AuditQuery(action_types=(action_type,)), limit=20)).entries


@either_order
async def test_a_budget_warning_names_the_slo_whose_budget_it_quotes(tight_first):
    """Checkout availability has 16.6% left and checkout latency 90%: the warning's 16.6% is availability's,
    so a drill-down on latency's chart leaves it out. Its words are as they were."""
    tight, _ = await _two(tight_first, 0.166, 0.9)
    agent = _agent("auto-approve")

    for _ in range(2):  # warning_sustained_cycles
        await _cycle(agent)

    [row] = await _rows("budget_warning")
    assert row.input_data["slo_id"] == tight.id
    assert row.description == "Its budget is down to 16.6% left: deploy fixes only."


@either_order
async def test_a_freeze_and_the_lift_it_makes_by_itself_name_the_slo_whose_budget_they_quote(tight_first):
    tight, _ = await _two(tight_first, 0.05, 0.9)
    agent = _agent("auto-approve")

    for _ in range(2):  # freeze_sustained_cycles
        await _cycle(agent)

    [freeze] = await _rows("enforce_deployment_freeze")
    assert (freeze.status, freeze.input_data["slo_id"]) == ("executed", tight.id)
    assert freeze.description.startswith("Its budget is down to 5.0% left")

    await _left(tight, 0.6)
    await _cycle(agent)

    [lift] = await _rows("lift_deployment_freeze")
    assert (lift.status, lift.input_data["slo_id"]) == ("executed", tight.id)
    assert lift.description == "Its budget is back to 60.0% left. Deploys can go ahead."


@either_order
async def test_a_freeze_asked_of_a_person_names_its_slo_from_the_ask_to_the_run(tight_first, registered):
    """Under the default policy the freeze waits for a person: its request, the row saying it was asked, the
    person's row and the row of its run, from the request's params, all name the SLO."""
    tight, _ = await _two(tight_first, 0.05, 0.9)

    for _ in range(2):
        await _cycle(registered)
    [request] = await _requests("pending")
    assert request.params["slo_id"] == tight.id

    resolved = await approval_workflow.resolve(request.id, ApprovalDecision(approved=True, decided_by="sam"))

    assert resolved.execution_status == "executed", resolved.execution_result
    rows = await _rows("enforce_deployment_freeze")
    assert sorted((row.status, row.input_data["slo_id"]) for row in rows) == [
        ("approved", tight.id), ("executed", tight.id), ("pending_approval", tight.id),
    ]


@either_order
async def test_a_freeze_request_closed_on_a_recovered_budget_names_the_slo_it_asked_about(tight_first):
    """The close is listed where the request is: a row naming no SLO would show on every SLO of the service,
    the close of a request none of them but one listed."""
    tight, _ = await _two(tight_first, 0.05, 0.9)
    agent = _agent()
    for _ in range(2):
        await _cycle(agent)
    [request] = await _requests("pending")

    await _left(tight, 0.6)
    await _cycle(agent)

    [row] = await _rows("close_freeze_request")
    assert (row.status, row.input_data) == ("executed", {"service": SERVICE, "approval_id": request.id, "slo_id": tight.id})
    assert row.description == f"Closed the freeze request on {SERVICE}: budget recovered"


async def test_a_freeze_request_an_edit_closes_names_the_slo_it_asked_about_not_the_one_edited(client):
    """A person's edit of one SLO closes every freeze request on the service: each row names its own request's
    SLO, so it goes where that request went."""
    tight, loose = await _two(True, 0.05, 0.9)
    request = await _freeze_request(slo_id=tight.id)

    assert (await client.patch(f"/api/slos/{loose.id}", json={"target": 0.99, "reason": "too tight for now"})).status_code == 200

    [row] = await _rows("close_freeze_request")
    assert (row.input_data["slo_id"], row.output_data) == (tight.id, {"approval_id": request, "closed_reason": "SLO changed"})


async def test_under_record_only_the_close_it_would_have_made_names_the_slo_it_asked_about():
    tight, _ = await _two(True, 0.5, 0.9)
    request = await _freeze_request(slo_id=tight.id)

    await _cycle(_agent("record-only"))

    [row] = await _rows("close_freeze_request")
    assert (row.status, row.input_data["approval_id"], row.input_data["slo_id"]) == ("skipped", request, tight.id)


async def test_a_lift_asked_of_a_person_names_no_slo():
    """Frozen while the SLO counted what it served, now counting every span: the agent asks. The ask's rows
    quote no budget, and an SLO's removal would close a request that named it."""
    slo = await _slo()
    await storage.save_slo_budget(SloBudget(
        slo_id=slo.id, budget_remaining=0.9, burn_rate=0.5, bad=10.0, total=100_000.0, allowed_bad=100.0,
        sli_set=SliSet.ALL, entry_lookback_days=7,
    ))
    await storage.start_deploy_freeze(SERVICE, reason="r", started_by="error-budget-agent", sli_sets={slo.id: "served"})

    await _cycle(_agent())

    [ask] = [a for a in await storage.list_approvals() if a.action_type == "lift_deploy_freeze"]
    [asked] = await _rows("lift_deploy_freeze")
    assert "slo_id" not in ask.params
    assert "slo_id" not in asked.input_data


async def test_a_deploys_warning_names_no_slo():
    [warning] = await _agent()._deploy_warnings(
        [{
            "is_likely_cause": True, "deploy_service": SERVICE, "deploy_version": "1.2.0",
            "deployed_at": "2026-11-15T01:00:00+00:00", "correlation_confidence": 0.8,
            "burn_rate_change": 1.5, "burn_rate_before": 0.5, "burn_rate_after": 2.0,
        }],
        [], {SERVICE: {"zone": "orange", "budget_remaining": 0.166}},
    )

    assert warning.action_type == "budget_warning"
    assert "slo_id" not in warning.params


async def test_an_llms_words_keep_the_slo_the_budgets_name(monkeypatch):
    """The budgets decide and an LLM writes words (_budgets_decide): the SLO stays the budgets' own."""
    llm = AsyncMock()
    llm.analyze = AsyncMock(return_value=LLMResponse(content=json.dumps({"service_assessments": [{
        "service": SERVICE, "zone": "orange", "avg_budget_remaining": 0.5, "min_budget_remaining": 0.166, "avg_burn_rate": 0.5,
        "max_burn_rate": 0.9, "needs_freeze": False, "can_lift_freeze": False, "deployment_recommendation": "Fixes only",
        "reasoning": "looks bad",
    }]}), model="m", usage={"input_tokens": 1, "output_tokens": 1}))
    monkeypatch.setattr(agent_module, "get_provider_for_scope", lambda *_a, **_k: llm)
    summary = {
        "service": SERVICE, "slo_count": 2, "avg_budget_remaining": 0.533, "min_budget_remaining": 0.166,
        "avg_burn_rate": 0.5, "max_burn_rate": 0.9, "tightest_slo_id": "tight", "zone": "orange", "slos": [],
    }

    analysis = await ErrorBudgetAgent().reason({"service_summaries": [summary], "active_freezes": []})

    assert llm.analyze.called
    [assessment] = analysis["service_assessments"]
    assert (assessment["reasoning"], assessment["tightest_slo_id"]) == ("looks bad", "tight")
