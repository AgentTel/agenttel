"""Budgets decide, and an LLM writes words.

    heuristic assessments, one per service ──▶ zone, figures, needs_freeze, can_lift_freeze
    a valid LLM answer ──▶ deployment_recommendation and reasoning, matched by service, only where
                           what it says of a freeze or lift agrees

So a really red service gets its request whatever a model says, and a freeze a person approved
isn't undone on a budget that hasn't recovered, with nobody asked. A freeze a person started isn't
undone by a budget at all.
"""

from __future__ import annotations

import json
import re
import uuid
from unittest.mock import AsyncMock

import pytest

from agenttel_server.agents.coordinator import AgentMessage
from agenttel_server.agents.error_budget import agent as agent_module
from agenttel_server.agents.error_budget.actions import enforce_deploy_freeze
from agenttel_server.agents.error_budget.handlers import (
    DEPLOY_ADVICE,
    LIFT_BUDGET,
    REASONING_BACK,
    REASONING_DOWN,
    WARNING_BUDGET,
    execute_freeze,
    reasoning_opening,
)
from agenttel_server.agents.error_budget.prompts import ERROR_BUDGET_SYSTEM
from agenttel_server.agents.error_budget.service_budgets import active_freezes
from agenttel_server.data.storage import storage
from agenttel_server.llm.base import LLMResponse
from agenttel_server.models.agent import AgentAction
from agenttel_server.models.audit import AuditQuery
from agenttel_server.models.capabilities import ToolCallContext
from agenttel_server.models.slo import SloDefinition, SloType
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.gate_scope import in_the_gate
from tests.test_freeze_request_closing import SERVICE, _agent, _cycle, _left, _requests

OTHER = "payments"
# A zone named by its colour, which a person never reads.
_COLOUR = re.compile(r"\b(?:green|yellow|orange|red)\b", re.IGNORECASE)


def _says(*assessments: dict) -> AsyncMock:
    llm = AsyncMock()
    llm.analyze = AsyncMock(return_value=LLMResponse(
        content=json.dumps({"service_assessments": list(assessments), "overall_summary": "summary"}), model="m",
        usage={"input_tokens": 1, "output_tokens": 1},
    ))
    return llm


def _answer(service: str = SERVICE, **fields) -> dict:
    return {"service": service, "deployment_recommendation": "LLM recommends", "reasoning": "LLM reasons", **fields}


def _using(monkeypatch, llm: AsyncMock) -> None:
    monkeypatch.setattr(agent_module, "get_provider_for_scope", lambda *_a, **_k: llm)


async def _slo_on(service: str, left: float):
    slo = SloDefinition(id=str(uuid.uuid4()), name=f"{service} availability", service_name=service, slo_type=SloType.AVAILABILITY, target=0.999)
    await storage.save_slo(slo)
    await _left(slo, left)
    return slo


async def _lifts() -> list:
    return (await storage.query_audit_entries(AuditQuery(action_types=("lift_deployment_freeze",)), limit=20)).entries


@pytest.mark.parametrize("answer", [
    _answer(needs_freeze=False),  # no, at red
    _answer(needs_freeze=False, zone="orange", min_budget_remaining=0.25),  # and a figure of its own
    _answer("elsewhere", needs_freeze=False),  # about another service only
    {"service": "checkout-service", "needs_freeze": True},  # a name of its own
], ids=["says no", "says no, with its own figure", "omits the service", "misnames the service"])
async def test_a_really_red_service_gets_its_request_whatever_the_llm_says(answer, memory_telemetry_store, monkeypatch):
    llm = _says(answer)
    _using(monkeypatch, llm)
    await _slo_on(SERVICE, 0.05)
    agent = _agent()

    for _ in range(3):
        await _cycle(agent)

    assert llm.analyze.called
    [request] = await _requests("pending")
    assert request.params["service"] == SERVICE
    assert request.params["budget_remaining"] == 0.05
    assert request.params["zone"] == "red"
    assert request.description == f"Record a deployment freeze on {SERVICE}?"


async def test_two_red_with_one_answered_get_one_request_each(memory_telemetry_store, monkeypatch):
    _using(monkeypatch, _says(_answer(needs_freeze=True)))
    await _slo_on(SERVICE, 0.05)
    await _slo_on(OTHER, 0.03)
    agent = _agent()

    for _ in range(3):
        await _cycle(agent)

    assert sorted(r.params["service"] for r in await _requests("pending")) == sorted([SERVICE, OTHER])


async def test_a_request_needs_no_yes_from_a_cached_analysis(memory_telemetry_store, monkeypatch):
    """On an unchanged budget one "no" is the analysis for every cycle: it held 12 cycles at 1 LLM call."""
    llm = _says(_answer(needs_freeze=False))
    _using(monkeypatch, llm)
    await _slo_on(SERVICE, 0.05)
    agent = _agent()

    for _ in range(3):
        await agent.run_cycle()  # the fingerprint stays: the analysis is reused

    assert llm.analyze.call_count == 1
    assert len(await _requests("pending")) == 1


async def test_words_that_argue_against_the_decision_go(memory_telemetry_store, monkeypatch):
    _using(monkeypatch, _says(_answer(needs_freeze=False, reasoning="This doesn't need a freeze")))
    await _slo_on(SERVICE, 0.05)
    agent = _agent()

    for _ in range(2):
        await _cycle(agent)

    [request] = await _requests("pending")
    assert "doesn't need a freeze" not in request.reasoning
    assert "doesn't need a freeze" not in str(request.params)


@pytest.mark.parametrize("flags", [{"needs_freeze": True}, {}], ids=["agrees", "says nothing of it"])
async def test_words_that_dont_argue_stay(flags, memory_telemetry_store, monkeypatch):
    _using(monkeypatch, _says(_answer(reasoning="The checkout path has been failing for hours", **flags)))
    await _slo_on(SERVICE, 0.05)
    agent = _agent()

    for _ in range(2):
        await _cycle(agent)

    [request] = await _requests("pending")
    assert request.reasoning == "The checkout path has been failing for hours"


@pytest.mark.parametrize("left", [0.05, 0.12])
async def test_an_approved_freeze_survives_an_llm_saying_lift(left, memory_telemetry_store, monkeypatch):
    """Below the margin: at 5% lifted on cycle 1 with nobody asked, and told "Deployments are now allowed"."""
    _using(monkeypatch, _says(_answer(can_lift_freeze=True, reasoning="All better")))
    await _slo_on(SERVICE, left)
    await storage.start_deploy_freeze(SERVICE, reason="approved", started_by="error-budget-agent")
    agent = _agent()

    for _ in range(4):
        await _cycle(agent)

    assert await storage.get_active_deploy_freeze(SERVICE) is not None
    assert await _lifts() == []


async def test_a_recovered_freeze_lifts_though_the_llm_says_no(memory_telemetry_store, monkeypatch):
    _using(monkeypatch, _says(_answer(can_lift_freeze=False)))
    await _slo_on(SERVICE, 0.4)
    await storage.start_deploy_freeze(SERVICE, reason="approved", started_by="error-budget-agent")

    await _cycle(_agent())

    assert await storage.get_active_deploy_freeze(SERVICE) is None
    [lift] = await _lifts()
    assert lift.description == "Its budget is back to 40.0% left: deploy with care."


async def test_a_frozen_green_service_lifts_beside_a_neighbour_the_llm_was_asked_about(memory_telemetry_store, monkeypatch):
    """The LLM is shown non-green services only, so this one had no assessment and stayed frozen."""
    llm = _says(_answer(OTHER))
    _using(monkeypatch, llm)
    await _slo_on(SERVICE, 0.9)
    await _slo_on(OTHER, 0.2)
    await storage.start_deploy_freeze(SERVICE, reason="approved", started_by="error-budget-agent")

    await _cycle(_agent())

    assert llm.analyze.called
    assert await storage.get_active_deploy_freeze(SERVICE) is None
    [lift] = await _lifts()
    assert lift.description == "Its budget is back to 90.0% left: safe to deploy."


async def test_the_figure_in_a_lift_is_the_budgets_whatever_the_llm_quotes(memory_telemetry_store, monkeypatch):
    _using(monkeypatch, _says(_answer(can_lift_freeze=True, min_budget_remaining=0.99)))
    await _slo_on(SERVICE, 0.4)
    await storage.start_deploy_freeze(SERVICE, reason="approved", started_by="error-budget-agent")

    await _cycle(_agent())

    [lift] = await _lifts()
    assert lift.description == "Its budget is back to 40.0% left: deploy with care."


@pytest.mark.parametrize(("policy", "freezes", "asks"), [("auto-approve", 1, 0), ("require-approval", 0, 1)])
async def test_a_hovering_budget_asks_once_and_lifts_nothing(policy, freezes, asks, memory_telemetry_store, monkeypatch):
    """An LLM following the prompt's own table, which has no 15% margin, gave 4 asks and 4 unasked lifts."""
    monkeypatch.setattr(agent_module, "get_provider_for_scope", lambda *_a, **_k: _says(_answer(needs_freeze=True, can_lift_freeze=True)))
    slo = await _slo_on(SERVICE, 0.095)
    agent = _agent(policy)

    for left in [0.095, 0.095, 0.12] * 4:
        await _left(slo, left)
        await _cycle(agent)

    assert await _lifts() == []
    assert len(await _requests()) == asks
    assert (await storage.get_active_deploy_freeze(SERVICE) is not None) is bool(freezes)


@pytest.mark.parametrize("llm", [True, False], ids=["with an LLM", "with none"])
async def test_a_freeze_a_person_started_stays_on_a_healthy_budget(llm, memory_telemetry_store, monkeypatch):
    """"Launch week, hold deploys": lifted on the next cycle, and the deploy check said deploy freely."""
    if llm:
        _using(monkeypatch, _says(_answer(OTHER)))
        await _slo_on(OTHER, 0.2)
    await _slo_on(SERVICE, 0.9)
    await storage.start_deploy_freeze(SERVICE, reason="launch week, hold deploys", started_by="sam")
    agent = _agent()

    for _ in range(3):
        await _cycle(agent)

    assert await storage.get_active_deploy_freeze(SERVICE) is not None
    assert await _lifts() == []
    [freeze] = await active_freezes()
    assert freeze["lifts_by_itself"] is False


async def test_an_llm_is_told_a_held_freeze_doesnt_lift(memory_telemetry_store, monkeypatch):
    llm = _says(_answer())
    _using(monkeypatch, llm)
    await _slo_on(SERVICE, 0.2)
    await storage.start_deploy_freeze(SERVICE, reason="mine", started_by="sam")

    await _cycle(_agent())

    assert llm.analyze.call_args.kwargs["data"]["budget_decisions"][SERVICE]["can_lift_freeze"] is False


@pytest.mark.parametrize(("left", "started_by", "opening"), [
    (0.05, None, f"{SERVICE}'s budget is down to 5.0% left: hold deploys."),
    (0.0, None, f"{SERVICE}'s budget is down to 0% left: hold deploys."),
    (0.2, None, f"{SERVICE}'s budget is down to 20.0% left: deploy fixes only."),
    (0.4, None, f"{SERVICE}'s budget is down to 40.0% left: deploy with care."),
    (0.4, "sam", f"{SERVICE}'s budget is down to 40.0% left: hold deploys."),
    (0.12, "error-budget-agent", f"{SERVICE}'s budget is down to 12.0% left: hold deploys."),
    (0.4, "error-budget-agent", f"{SERVICE}'s budget is back to 40.0% left: deploy with care."),
    (0.2, "error-budget-agent", f"{SERVICE}'s budget is back to 20.0% left: deploy fixes only."),
], ids=[
    "red", "spent", "orange", "yellow", "frozen, held for a person", "frozen, under the line it lifts at",
    "lifted, back in yellow", "lifted, back in orange",
])
async def test_an_llm_is_told_how_its_reasoning_opens(left, started_by, opening, memory_telemetry_store, monkeypatch):
    """With the budget left and the deploy advice as the service's notices give them, for it to copy: given
    only the zone and a fraction, it named the zone's colour on a freeze request's "Why" and rounded the
    figure its own way."""
    llm = _says(_answer())
    _using(monkeypatch, llm)
    await _slo_on(SERVICE, left)
    if started_by:
        await storage.start_deploy_freeze(SERVICE, reason="r", started_by=started_by)

    await _cycle(_agent())

    assert llm.analyze.call_args.kwargs["data"]["budget_decisions"][SERVICE]["opening"] == opening


def test_a_freeze_lifted_back_in_green_ends_its_budget_with_greens_advice():
    """Every reason ends with its zone's advice: green's is "safe to deploy", from the green deploy headline."""
    assert reasoning_opening(SERVICE, 0.62, "green", frozen=True, lifts=True) == (
        f"{SERVICE}'s budget is back to 62.0% left: safe to deploy."
    )


def test_the_reasoning_opens_with_its_notices_words():
    """A warning's and a freeze's budget, and a lift's, naming the service where they say "Its"."""
    assert REASONING_DOWN.replace("{service}'s", "Its") == WARNING_BUDGET
    assert REASONING_BACK.replace("{service}'s", "Its") + "." == LIFT_BUDGET


async def test_an_llm_is_told_of_the_healthy_services_without_a_zones_colour(memory_telemetry_store, monkeypatch):
    """Its overall summary is the budget report's line: told of "1 services in green zone", it could copy the
    colour there."""
    llm = _says(_answer(OTHER))
    _using(monkeypatch, llm)
    await _slo_on(SERVICE, 0.9)
    await _slo_on(OTHER, 0.2)

    await _cycle(_agent())

    told = llm.analyze.call_args.kwargs["data"]["stable_services_summary"]
    assert told.startswith("1 services"), told
    assert not _COLOUR.search(told), told


def test_the_prompts_guidance_on_deploys_names_no_zones_colour():
    """Asked never to name a zone's colour, an LLM was told not to wait until a budget "hits red" and to
    tighten "even if the current zone is yellow". Only the zones table names one, to read the data's `zone`
    as the agent's deploy advice."""
    lines = ERROR_BUDGET_SYSTEM.splitlines()
    table = [line for line in lines if line.startswith("|")]
    assert not _COLOUR.search("\n".join(line for line in lines if not line.startswith("|")))
    for zone, advice in DEPLOY_ADVICE.items():
        assert any(line.startswith(f"| {zone} ") and f"| {advice}" in line for line in table), f"no row reads {zone} as {advice!r}"


async def test_a_red_zone_of_a_services_own_doesnt_lift(memory_telemetry_store, monkeypatch):
    """A red line of 30% with 20% left: it read "budget recovered" and went round again."""
    monkeypatch.setattr(agent_module, "get_provider_for_scope", lambda *_a, **_k: _says(_answer()))
    slo = await _slo_on(SERVICE, 0.2)
    await storage.start_deploy_freeze(SERVICE, reason="r", started_by="error-budget-agent")
    agent = _agent("auto-approve")
    await agent.memory.set(f"zone_thresholds_{SERVICE}", {"green": 0.5, "yellow": 0.4, "orange": 0.3})

    for _ in range(4):
        await _left(slo, 0.2)
        await _cycle(agent)

    assert await _lifts() == []


def _names_a_reallocation_to(service: str) -> AsyncMock:
    llm = AsyncMock()
    llm.analyze = AsyncMock(return_value=LLMResponse(
        content=json.dumps({
            "service_assessments": [_answer()],
            "reallocation_recommendations": [{"from_service": OTHER, "to_service": service, "reasoning": "slack"}],
            "overall_summary": "summary",
        }), model="m", usage={"input_tokens": 1, "output_tokens": 1},
    ))
    return llm


async def _reallocations() -> int:
    return len((await storage.query_audit_entries(AuditQuery(action_types=("recommend_budget_reallocation",)), limit=50)).entries)


async def test_an_llm_cant_name_a_reallocation_to_a_service_that_isnt_red(memory_telemetry_store, monkeypatch):
    """A row every cycle, on one LLM call."""
    _using(monkeypatch, _names_a_reallocation_to(SERVICE))
    await _slo_on(SERVICE, 0.4)
    await _slo_on(OTHER, 0.9)
    agent = _agent()

    for _ in range(4):
        await _cycle(agent)

    assert await _reallocations() == 0


async def test_each_episode_in_the_red_gets_its_reallocation(memory_telemetry_store, monkeypatch):
    _using(monkeypatch, _names_a_reallocation_to(SERVICE))
    slo = await _slo_on(SERVICE, 0.05)
    await _slo_on(OTHER, 0.9)
    agent = _agent()

    counts = []
    for left in (0.05, 0.4, 0.05):
        for _ in range(3):
            await _left(slo, left)
            await _cycle(agent)
        counts.append(await _reallocations())

    assert counts == [1, 1, 2]


async def test_a_freeze_asked_for_through_the_tool_stays_once_approved(memory_telemetry_store):
    await _slo_on(SERVICE, 0.9)
    action = AgentAction(
        id="a1", agent_id="error-budget-agent", action_type="enforce_deployment_freeze", description="d",
        params={"service": SERVICE, "reason": "launch week", "requested_by": "sam"},
        tenant_id=get_tenant_id(),
    )
    with in_the_gate("error-budget-agent"):
        await execute_freeze("error-budget-agent", action, lift="15%")
    agent = _agent()

    for _ in range(2):
        await _cycle(agent)

    assert (await storage.get_active_deploy_freeze(SERVICE)).started_by == "sam"
    answer = await agent._handle_can_deploy(AgentMessage(from_agent="t", to_agent=agent.id, query="can_deploy", params={"service": SERVICE}))
    assert answer["can_deploy"] is False and "sam" in answer["reason"] and answer["zone"] == "green"


async def test_a_tool_freeze_with_no_name_on_it_isnt_the_agents(memory_telemetry_store):
    """Under auto-approve the tool runs this handler, not execute_freeze."""
    await _slo_on(SERVICE, 0.9)
    context = ToolCallContext(tenant_id=get_tenant_id(), caller_agent_id="")
    with in_the_gate("error-budget-agent"):
        await enforce_deploy_freeze({"reason": "launch week"}, context, SERVICE)

    for _ in range(2):
        await _cycle(_agent())

    assert (await storage.get_active_deploy_freeze(SERVICE)).started_by == "freeze tool"


@pytest.mark.parametrize("started_by", ["other-agent", "release-agent"])
async def test_only_the_agents_own_freeze_lifts_on_a_budget(started_by, memory_telemetry_store):
    """Who started it is a name: another agent's plan, or a person whose name ends like one."""
    await _slo_on(SERVICE, 0.9)
    await storage.start_deploy_freeze(SERVICE, reason="launch week", started_by=started_by)
    agent = _agent()

    await _cycle(agent)

    assert (await storage.get_active_deploy_freeze(SERVICE)).started_by == started_by
    answer = await agent._handle_can_deploy(AgentMessage(from_agent="t", to_agent=agent.id, query="can_deploy", params={"service": SERVICE}))
    assert answer["can_deploy"] is False and started_by in answer["reason"] and "launch week" in answer["reason"]
