"""The Error Budget agent's rows that quote a budget name the SLO whose budget it is, and a lift its freeze's.

    a service's budget ──▶ its tightest SLO's (summarize) ──▶ a warning and a freeze quote it
        └─▶ their params carry that SLO's slo_id, and so does every row of theirs: an SLO's drill-down
            reads input_data.slo_id and leaves out a row that names another SLO
        └─▶ the burn a freeze quotes, and a warning carries, is that SLO's, not another's that burns faster;
            two SLOs with the same least left: the one made first
    a lift by itself ──▶ quotes it too, but names the SLO its freeze named (freeze_slo), whichever has the
                         least left by then: asked, approved, run or only recorded. A freeze that named
                         none: the tightest now. It names that freeze, from the read that found it isn't
                         held, and lifts it only while it's on: ended or replaced by the time it runs,
                         nothing, naming the SLO it named; a person's freeze that replaced it after that
                         read is never the one it decides on
    a lift by hand ──▶ names the SLO its freeze named too (freeze_slo), so it's listed on that SLO's
                       drill-down alone. A freeze made by hand, or one that named none: none
    a request to lift or override a freeze: a person's override, a lift asked for through a tool, or the
    agent's ask to a person once what an SLO counts changed
        └─▶ read once, in one read, the freeze on its service and the SLO it named (asked_freeze): a
            person's before policy, which with no freeze on, or a read of the freeze that fails, asks nobody
            under any policy, its one row a run's that lifted nothing, naming none, and its answer "checkout
            wasn't frozen" or "The action failed". The request keeps that read beside its params
            (ask_freeze_id, ask_slo_id): its params name none, so an SLO's removal leaves it. The agent's own
            ask names its freeze in its params, and reads that freeze's SLO alone
        └─▶ approved, it lifts that freeze or nothing, never one that began since; waiting, it closes once
            that freeze ends. One that kept no freeze (saved before requests kept theirs) lifts whatever is
            on, as before
        └─▶ every row of it names that SLO: the ask's, the person's approval or rejection, and its run's,
            lifted or not, and its close, done or only recorded, none reading it again. A freeze made by
            hand, or one that named none: none
        └─▶ a request that kept no SLO (the read of its freeze's row failed, or saved before requests kept
            it): its run reads the SLO the freeze named once it lifts (lifted_freeze_slo), and the approval
            names what it read
        └─▶ one nobody is asked, only recorded or refused by its policy: its row names that SLO, a person's
            from the read before policy, the agent's own ask read as it's written; a read of the freeze's row
            that fails: none
    a lift through a tool run at once ──▶ reads it once it lifts, as a lift by hand does
    a lift by hand or a run, once it lifts, whose read of that SLO fails (lifted_freeze_slo)
        └─▶ done all the same, as its row and its answer or approval say, naming none; a request whose read
            of the freeze's row fails is asked all the same, keeping the freeze and no SLO
    a freeze request closed ──▶ its close's rows name the SLO the request named (close_freeze_requests),
                                whether its budget recovered or an SLO's edit closed it
    a deploy's warning ──▶ names the SLO whose burn the deploy moved, when its correlation names one
                           (tests/test_error_budget_service_budgets.py); one whose correlation names none: none

The SLO with the least budget left is made first or second (``tight_first``), so a row naming whichever
SLO the store lists first doesn't pass.
"""

from __future__ import annotations

import json
import uuid
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from agenttel_server.agents.capabilities import capability_registry
from agenttel_server.agents.error_budget import agent as agent_module
from agenttel_server.agents.error_budget.agent import ErrorBudgetAgent
from agenttel_server.agents.error_budget.service_budgets import NOT_FROZEN
from agenttel_server.agents.registry import agent_registry
from agenttel_server.auth.errors import register_auth_error_handlers
from agenttel_server.auth.models import Role
from agenttel_server.data.storage import storage
from agenttel_server.llm.base import LLMResponse
from agenttel_server.main import include_mcp_routes
from agenttel_server.models.agent import AgentAction
from agenttel_server.models.approval import ApprovalDecision, ApprovalRequest
from agenttel_server.models.audit import AuditEntry, AuditQuery
from agenttel_server.models.capabilities import ACTION_FAILED_MESSAGE
from agenttel_server.models.slo import SloBudget, SloDefinition
from agenttel_server.models.telemetry_store import SliSet
from agenttel_server.platform import approval as approval_module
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
# What an approved request to lift a freeze says when the freeze it was asked about had ended or was replaced
ENDED = agent_module.LIFT_ASK_FREEZE_ENDED.format(service=SERVICE)
# The output of a lift refused because the freeze it was decided on, or asked about, ended or was replaced: the
# agent's own, run at once or its ask approved too late (lift_found_nothing), and a person's override or lift through
# a tool approved too late. freeze_active is the freeze the row is about, not the service, which a newer freeze may hold
REFUSED_OUTPUT = {"service": SERVICE, "freeze_active": False, "result": ENDED}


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
    assert lift.description == "Its budget is back to 60.0% left: safe to deploy."


async def _frozen_on(tight_first: bool, agent: ErrorBudgetAgent) -> tuple[SloDefinition, SloDefinition]:
    """A freeze the agent recorded by itself on the SLO with 5% left, then the budgets back with the other SLO
    now the one with the least left (40% to 60%): (the SLO it froze on, the other)."""
    froze_on, other = await _two(tight_first, 0.05, 0.9)
    for _ in range(2):  # freeze_sustained_cycles
        await _cycle(agent)
    [freeze] = await _rows("enforce_deployment_freeze")
    assert (freeze.status, freeze.input_data["slo_id"]) == ("executed", froze_on.id)
    await _left(froze_on, 0.6)
    await _left(other, 0.4)
    return froze_on, other


@either_order
async def test_a_lift_names_the_slo_its_freeze_named_when_another_has_the_least_left_by_then(tight_first):
    """Frozen on checkout availability's 5%, lifted with checkout latency the lower at 40%: the lift is listed
    where the freeze is, on availability's drill-down. It quotes the service's budget, as ever."""
    agent = _agent("auto-approve")
    froze_on, _ = await _frozen_on(tight_first, agent)

    await _cycle(agent)

    [lift] = await _rows("lift_deployment_freeze")
    assert (lift.status, lift.input_data["slo_id"]) == ("executed", froze_on.id)
    assert lift.description == "Its budget is back to 40.0% left: deploy with care."


@either_order
async def test_a_lift_a_person_approves_names_the_slo_its_freeze_named(tight_first, registered, monkeypatch):
    """The freeze approved by a person and run, then a lift its policy sends to a person (a service on the
    approval list): the ask, the person's row and the run's row name the SLO the freeze named."""
    from agenttel_server.core.policy import PolicyDecision, policy_engine

    froze_on, other = await _two(tight_first, 0.05, 0.9)
    for _ in range(2):
        await _cycle(registered)
    [request] = await _requests("pending")
    assert (await approval_workflow.resolve(request.id, ApprovalDecision(approved=True, decided_by="sam"))).execution_status == "executed"
    await _left(froze_on, 0.6)
    await _left(other, 0.4)
    monkeypatch.setitem(policy_engine._overrides, "lift_deployment_freeze", PolicyDecision.REQUIRE_APPROVAL)

    await _cycle(registered)
    [ask] = [a for a in await storage.list_approvals(status="pending") if a.action_type == "lift_deployment_freeze"]
    resolved = await approval_workflow.resolve(ask.id, ApprovalDecision(approved=True, decided_by="sam"))

    assert resolved.execution_status == "executed", resolved.execution_result
    assert ask.params["slo_id"] == froze_on.id
    assert sorted((row.status, row.input_data["slo_id"]) for row in await _rows("lift_deployment_freeze")) == [
        ("approved", froze_on.id), ("executed", froze_on.id), ("pending_approval", froze_on.id),
    ]


@either_order
async def test_under_record_only_the_lift_it_would_have_made_names_the_slo_its_freeze_named(tight_first):
    froze_on, _ = await _frozen_on(tight_first, _agent("auto-approve"))

    await _cycle(_agent("record-only"))

    [lift] = await _rows("lift_deployment_freeze")
    assert (lift.status, lift.input_data["slo_id"]) == ("skipped", froze_on.id)
    assert await storage.get_active_deploy_freeze(SERVICE) is not None


async def test_a_lift_of_a_freeze_with_no_row_of_its_own_names_the_one_with_the_least_left_now():
    """A freeze whose row the audit log no longer has keeps the lift as it was: it names the SLO whose budget
    the service's is now. An earlier freeze's row, which named one, isn't this freeze's."""
    agent = _agent("auto-approve")
    _, other = await _frozen_on(True, agent)
    await storage.lift_deploy_freeze(SERVICE, lifted_by="sam")
    await storage.start_deploy_freeze(SERVICE, reason="r", started_by="error-budget-agent")

    await _cycle(agent)

    [lift] = await _rows("lift_deployment_freeze")
    assert (lift.status, lift.input_data["slo_id"]) == ("executed", other.id)


# --- the lift the agent makes by itself lifts only the freeze it decided to lift ---


async def _lift_decided(agent: ErrorBudgetAgent, monkeypatch, before_its_run=None) -> AgentAction:
    """A cycle of ``agent`` that decides to lift by itself, ``before_its_run`` done between its decision and its run,
    as a person, or another run, could: the lift as it was decided."""
    act, decided = agent.act, []

    async def acting(action):
        if action.action_type == "lift_deployment_freeze" and not decided:
            decided.append(action.model_copy(deep=True))
            if before_its_run is not None:
                await before_its_run()
        return await act(action)

    monkeypatch.setattr(agent, "act", acting)
    await _cycle(agent)
    [lift] = decided
    return lift


@either_order
@pytest.mark.parametrize("meanwhile", ["nothing", "a-persons-freeze", "the-agents-freeze"])
async def test_the_lift_it_makes_by_itself_lifts_only_the_freeze_it_decided_to_lift(
    tight_first, meanwhile, client, as_role, monkeypatch, sent,
):
    """The agent decides to lift its freeze on checkout availability's 5%, the budget back over its lift line: the lift
    names that freeze (freeze_id), and run with it still on, lifts it. Before the lift runs, that freeze can end and
    another begin, a person's, or the agent's own naming checkout latency: the lift acts only on the freeze it decided
    to lift, so nothing is lifted, the newer freeze stays on, and no notice goes out. Its row says so, "Nothing
    lifted: the freeze on checkout had already ended.", with the budget it was decided on, naming the SLO of the freeze
    that ended, so it's on availability's drill-down alone, read there by its label alone (freeze_active false)."""
    froze_on, other = await _frozen_on(tight_first, _agent("auto-approve"))
    freeze = await storage.get_active_deploy_freeze(SERVICE)
    newer: list = []

    async def replaced():
        newer.append(await _replaced(other, by="u-ops" if meanwhile == "a-persons-freeze" else "error-budget-agent"))

    sent.clear()
    lift = await _lift_decided(_agent("auto-approve"), monkeypatch, None if meanwhile == "nothing" else replaced)

    assert (lift.params["freeze_id"], lift.params["slo_id"]) == (freeze.id, froze_on.id)
    [run] = await _rows("lift_deployment_freeze")
    operator = await as_role(Role.OPERATOR)
    if meanwhile == "nothing":
        assert (run.status, run.input_data) == ("executed", lift.params)
        assert await storage.get_active_deploy_freeze(SERVICE) is None
        assert sent == [f"Deployment freeze lifted on {SERVICE}"]
        return
    assert (await storage.get_active_deploy_freeze(SERVICE)).id == newer[0].id
    assert _whole(run) == {
        "agent_id": "error-budget-agent", "action_type": "lift_deployment_freeze",
        "description": "Its budget is back to 40.0% left.", "input_data": lift.params,
        "output_data": {"service": SERVICE, "freeze_active": False, "result": ENDED}, "status": "failed",
        "actor_kind": "agent", "actor": "error-budget-agent", "service": SERVICE, "operation": None,
        "outcome": "failed", "outcome_detail": ENDED, "approved_by": None,
    }
    assert sent == []
    assert await _listed_for(client, operator, froze_on) == [(run.id, "Tried to lift a freeze")]
    assert await _listed_for(client, operator, other) == []


@pytest.mark.parametrize("by", ["u-ops", "error-budget-agent"], ids=["a-persons-freeze", "the-agents-freeze"])
async def test_the_lift_it_makes_by_itself_approved_once_another_freeze_replaced_its_own_lifts_nothing(
    by, registered, monkeypatch,
):
    """Under a policy that asks before the agent's own lift (a policy override of it), a person approves it once
    another freeze replaced the one it decided to lift: nothing is lifted, the newer freeze stays on, and the
    approval's result says why."""
    from agenttel_server.core.policy import PolicyDecision, policy_engine

    froze_on, other = await _frozen_on(True, _agent("auto-approve"))
    freeze = await storage.get_active_deploy_freeze(SERVICE)
    monkeypatch.setitem(policy_engine._overrides, "lift_deployment_freeze", PolicyDecision.REQUIRE_APPROVAL)
    await _cycle(registered)
    [ask] = [a for a in await storage.list_approvals(status="pending") if a.action_type == "lift_deployment_freeze"]
    assert (ask.params["freeze_id"], ask.params["slo_id"]) == (freeze.id, froze_on.id)
    newer = await _replaced(other, by=by)

    resolved = await approval_workflow.resolve(ask.id, ApprovalDecision(approved=True, decided_by="sam"))

    assert (resolved.execution_status, resolved.execution_result) == ("failed", ENDED)
    assert (await storage.get_active_deploy_freeze(SERVICE)).id == newer.id


async def test_the_agent_decides_no_lift_once_the_freeze_it_saw_has_ended(monkeypatch):
    """The run saw checkout frozen, but by the time it decides, that freeze has ended: there's no freeze it decided to
    lift, so it decides no lift, and none runs later to lift one that began since."""
    await _frozen_on(True, _agent("auto-approve"))
    agent = _agent("auto-approve")
    decide = agent.decide

    async def deciding(analysis):
        assert SERVICE in analysis["active_freezes"]  # the run saw it
        await storage.lift_deploy_freeze(SERVICE, lifted_by="sam")
        return await decide(analysis)

    monkeypatch.setattr(agent, "decide", deciding)
    await _cycle(agent)

    assert await _rows("lift_deployment_freeze") == []


@pytest.mark.parametrize("decides", ["lift", "ask"])
async def test_a_persons_freeze_that_replaced_its_own_after_it_read_the_freezes_is_never_the_one_it_decides_on(
    decides, monkeypatch,
):
    """The agent reads the freezes on to decide and finds its own on checkout, one it lifts by itself. Before it
    decides, a person lifts that freeze by hand and starts their own, held for their reasons. It decides on the freeze
    it read, never reading another: its lift by itself names its own freeze, so run, it lifts nothing and the person's
    freeze stays on; or, what checkout availability counts having changed since it froze, its ask to a person is about
    its own freeze. Never the person's: the agent neither lifts it nor asks anyone to."""
    if decides == "lift":
        _, other = await _frozen_on(True, _agent("auto-approve"))
    else:
        _, other, _ = await _frozen_while_served()
    read = await storage.get_active_deploy_freeze(SERVICE)
    agent = _agent("auto-approve")
    lift, persons = agent._lift, []

    async def deciding(*args, **kwargs):
        if not persons:
            persons.append(await _replaced(other, by="u-ops"))
        return await lift(*args, **kwargs)

    monkeypatch.setattr(agent, "_lift", deciding)
    await _cycle(agent)

    assert (await storage.get_active_deploy_freeze(SERVICE)).id == persons[0].id
    asks = [a for a in await storage.list_approvals(status="pending") if a.action_type == "lift_deploy_freeze"]
    if decides == "lift":
        [run] = await _rows("lift_deployment_freeze")
        assert (run.status, run.input_data["freeze_id"], run.outcome_detail) == ("failed", read.id, ENDED)
        assert asks == []
    else:
        assert await _rows("lift_deployment_freeze") == []
        assert [a.params["freeze_id"] for a in asks] == [read.id]


by_hand = pytest.mark.parametrize("route", [
    "/api/error-budget/services/{service}/unfreeze",
    "/api/agents/error-budget-agent/services/{service}/unfreeze",
], ids=["error-budget", "agents"])


async def _lift_by_hand(
    client, operator: dict[str, str], route: str = "/api/error-budget/services/{service}/unfreeze",
) -> AuditEntry:
    """A person lifts the service's freeze by hand (manual_unfreeze): the row it writes."""
    resp = await client.post(route.format(service=SERVICE), json={}, headers=operator)
    assert resp.json()["data"]["was_frozen"] is True, resp.text
    [row] = [row for row in await _rows("lift_deployment_freeze") if row.actor_kind == "person"]
    return row


async def _listed_for(
    client, operator: dict[str, str], slo: SloDefinition, action: str = "lift_deployment_freeze",
) -> list[tuple[str, str]]:
    """The lifts an SLO's drill-down reads (GET /api/audit slo=), those that name it or none, by id and label."""
    resp = await client.get(f"/api/audit?service={SERVICE}&slo={slo.id}&action={action}", headers=operator)
    return [(entry["id"], entry["action_label"]) for entry in resp.json()["data"]]


@either_order
@by_hand
async def test_a_lift_by_hand_names_the_slo_its_freeze_named(tight_first, route, client, as_role):
    """Frozen on checkout availability's 5%, lifted by a person with checkout latency the lower at 40%: the lift
    names the SLO the freeze named, as the agent's own lift would, so it's on availability's drill-down and not on
    latency's. Its words are as they were."""
    froze_on, other = await _frozen_on(tight_first, _agent("auto-approve"))
    operator = await as_role(Role.OPERATOR)

    lift = await _lift_by_hand(client, operator, route)

    assert lift.input_data == {"note": None, "slo_id": froze_on.id}
    assert (lift.status, lift.description) == ("executed", f"Manual unfreeze: {SERVICE} by {lift.actor}")
    assert await _listed_for(client, operator, froze_on) == [(lift.id, "Lifted a freeze")]
    assert await _listed_for(client, operator, other) == []


async def test_a_lift_by_hand_of_a_freeze_made_by_hand_names_no_slo(client, as_role):
    """A person's freeze quotes no budget and names no SLO, so its lift names none and is listed on every SLO of
    the service, as before. An earlier freeze's row, which named one, isn't this freeze's."""
    froze_on, other = await _frozen_on(True, _agent("auto-approve"))
    await storage.lift_deploy_freeze(SERVICE, lifted_by="sam")
    operator = await as_role(Role.OPERATOR)
    resp = await client.post(f"/api/error-budget/services/{SERVICE}/freeze", json={"note": "release train"}, headers=operator)
    assert resp.json()["data"]["already_frozen"] is False, resp.text

    lift = await _lift_by_hand(client, operator)

    assert lift.input_data == {"note": None}
    assert await _listed_for(client, operator, froze_on) == [(lift.id, "Lifted a freeze")]
    assert await _listed_for(client, operator, other) == [(lift.id, "Lifted a freeze")]


@pytest.fixture
def freeze_row_unread(monkeypatch):
    """Called, the read of a freeze's own row (freeze_slo) fails from then on, as an audit log that's down would;
    every other read works. Called with False, it reads again."""
    from agenttel_server.agents.error_budget.service_budgets import FREEZE_ACTION_TYPES

    real = storage.query_audit_entries
    down = {"now": False}

    async def read(query: AuditQuery, *args, **kwargs):
        if down["now"] and query.action_types == FREEZE_ACTION_TYPES:
            raise ConnectionError("postgres down")
        return await real(query, *args, **kwargs)

    monkeypatch.setattr(storage, "query_audit_entries", read)

    def unread(now: bool = True) -> None:
        down["now"] = now

    return unread


@by_hand
async def test_a_lift_by_hand_stands_when_its_freezes_slo_cant_be_read(route, client, as_role, freeze_row_unread, caplog):
    """The SLO the freeze named is read once the freeze is lifted (lifted_freeze_slo). When that read fails, the
    freeze is off all the same, so the person is told it was frozen and the row says it was lifted, naming none:
    it's listed on every SLO of the service, as a lift that names none is. The failure is logged."""
    froze_on, other = await _frozen_on(True, _agent("auto-approve"))
    operator = await as_role(Role.OPERATOR)
    freeze_row_unread()

    lift = await _lift_by_hand(client, operator, route)

    assert await storage.get_active_deploy_freeze(SERVICE) is None
    assert (lift.status, lift.input_data) == ("executed", {"note": None})
    assert lift.description == f"Manual unfreeze: {SERVICE} by {lift.actor}"
    for slo in (froze_on, other):
        assert await _listed_for(client, operator, slo) == [(lift.id, "Lifted a freeze")]
    assert f"Failed to read the SLO the freeze on {SERVICE} named: postgres down" in caplog.text


async def test_a_lift_by_hand_of_a_freeze_whose_row_names_no_slo_names_none(client, as_role):
    """The freeze's own row, from before freezes named their SLO: its id and no slo_id. A person's lift of it
    names none, where the agent's would name the SLO whose budget the service's is now: it quotes no budget."""
    from agenttel_server.platform.audit import audit_logger

    await _left(await _slo(), 0.6)
    freeze, _ = await storage.start_deploy_freeze(SERVICE, reason="r", started_by="error-budget-agent")
    await audit_logger.log_action(
        agent_id="error-budget-agent", action_type="enforce_deployment_freeze", description="r",
        input_data={"service": SERVICE, "zone": "red", "budget_remaining": 0.05, "burn_rate": 3.1},
        output_data={"service": SERVICE, "freeze_active": True, "freeze_id": freeze.id},
    )

    lift = await _lift_by_hand(client, await as_role(Role.OPERATOR))

    assert lift.input_data == {"note": None}


# --- requests to lift or override a freeze: a person's override, a lift asked for through a tool, the agent's ask ---


@pytest.fixture
def with_tools(registered):
    """Its tools registered too, as at startup, so /mcp can ask it to lift a freeze."""
    before = capability_registry.get_tools(agent_id=registered.id)
    capability_registry.register_tools(registered.id, registered.register_capabilities())
    yield registered
    capability_registry.unregister_tools(registered.id)
    if before:
        capability_registry.register_tools(registered.id, before)


@pytest.fixture
async def mcp():
    """POST /mcp, as the app serves it."""
    app = FastAPI()
    register_auth_error_handlers(app)
    include_mcp_routes(app)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


# A lift asked for through the agent's tool (tools.py, lift_deploy_freeze), as an MCP client sends it
LIFT_TOOL_CALL = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
    "name": "error-budget-agent/lift_deploy_freeze", "arguments": {"service": SERVICE, "reason": "Release train"},
}}
# Its params, as its request keeps them: the reason the person gave, kept as their note too (tools.py, persons_note), the
# words an SLO's drill-down shows after their row's label
LIFT_TOOL_PARAMS = {"service": SERVICE, "reason": "Release train", "note": "Release train"}


def _whole(row: AuditEntry) -> dict[str, object]:
    """A row as it's kept, but for what every row has of its own: its id, when it was written and the cycle it joins
    (tests/test_agent_cycle_rows.py checks that join)."""
    return row.model_dump(exclude={"id", "timestamp", "duration_ms", "cycle_id"})


def _lifted(freeze) -> dict[str, object]:
    """The output of a run that lifted the freeze (handlers.py, execute_lift_freeze)."""
    return {"service": SERVICE, "freeze_active": False, "freeze_duration_started": freeze.started_at.isoformat()}


def _asked_to_override(service: str = SERVICE, **named: object) -> dict[str, object]:
    """The row of a person's ask to override the freeze on ``service`` (ErrorBudgetAgent.act), but for its id and time."""
    return {
        "agent_id": "error-budget-agent", "action_type": "override_deployment_freeze",
        "description": f"Override freeze for {service}", "input_data": {"service": service, **named}, "output_data": {},
        "status": "pending_approval", "actor_kind": "agent", "actor": "error-budget-agent", "service": service,
        "operation": None, "outcome": "pending", "outcome_detail": "Waiting for approval", "approved_by": None,
    }


# How a person decides: approved and run, rejected, or approved once the freeze had ended, so its run lifts nothing
decisions = pytest.mark.parametrize("decided", ["approved", "rejected", "freeze-ended"])
# Where: on the Approvals page (POST /api/approvals/{id}), or through the action gate by the action's id
# (actions.approve_and_execute, reject_action), as a tool does
routes = pytest.mark.parametrize("route", ["approvals", "gate"])


async def _decide(client, operator: dict[str, str], request, route: str, approved: bool) -> str:
    """A person approves or rejects ``request`` through ``route``: who they are."""
    from agenttel_server.platform.actions import approve_and_execute, reject_action

    if route == "approvals":
        resp = await client.post(f"/api/approvals/{request.id}", json={"approved": approved}, headers=operator)
        assert resp.status_code == 200, resp.text
        return resp.json()["data"]["resolved_by"]
    person = (await client.get("/api/auth/me", headers=operator)).json()["username"]
    decide = approve_and_execute if approved else reject_action
    out = await decide(request.action_id, user_id=person)
    assert out["success"] is True, out
    return person


def _decision(request, person: str, route: str, decided: str, result: str | None = None, **named: object) -> dict[str, object]:
    """The person's row of deciding ``request`` (ApprovalWorkflow.resolve) through ``route``, its run having done
    ``result`` when approved, but for its id and time."""
    approved = decided != "rejected"
    comment = ("Approved" if approved else "Rejected") if route == "gate" else ""
    ran = {"run_logged": True, "execution_status": "executed" if decided == "approved" else "failed", "execution_result": result}
    return {
        "agent_id": "error-budget-agent", "action_type": request.action_type,
        "description": f"{'Approved' if approved else 'Rejected'} by {person}: {request.description}",
        "input_data": {**request.params, **named},
        "output_data": {
            "approval_id": request.id, "comment": comment,
            **(ran if approved else {"execution_status": None, "execution_result": None}),
        },
        "status": "approved" if approved else "rejected", "actor_kind": "person", "actor": person, "service": SERVICE,
        "operation": None, "outcome": "executed" if approved else "denied",
        "outcome_detail": None if approved else f"Rejected by {person}", "approved_by": person if approved else None,
    }


def _decided_label(decided: str, what: str) -> str:
    return f"{'Rejected' if decided == 'rejected' else 'Approved'} a request to {what}"


@either_order
@decisions
@routes
async def test_every_row_of_an_override_names_the_slo_its_ask_named(
    tight_first, decided, route, registered, client, as_role, freeze_row_unread, caplog,
):
    """A person asks to override the freeze the agent recorded on checkout availability's 5%, with checkout latency the
    lower at 40% by then: its request keeps that SLO, read once as it's asked (ask_slo), beside params that stay the
    person's. A person approves it, rejects it, or approves it once the freeze has ended, so its run lifts nothing: the
    row of the ask, the person's and the run's (none when rejected) all name that SLO, so they're on availability's
    drill-down and not on latency's. None reads it again: the read of the freeze's row fails from the ask on, and
    nothing is logged. Only the SLO they name changes: their labels, words and every other field are as they were."""
    froze_on, other = await _frozen_on(tight_first, _agent("auto-approve"))
    freeze = await storage.get_active_deploy_freeze(SERVICE)
    operator = await as_role(Role.OPERATOR)
    assert (await client.post(f"/api/error-budget/services/{SERVICE}/override", headers=operator)).status_code == 200
    [request] = await approval_workflow.list_pending()
    assert (request.params, request.ask_slo_id) == ({"service": SERVICE}, froze_on.id)
    freeze_row_unread()
    if decided == "freeze-ended":
        await storage.lift_deploy_freeze(SERVICE, lifted_by="sam")

    person = await _decide(client, operator, request, route, decided != "rejected")

    rows = await _rows("override_deployment_freeze")
    [ask] = [row for row in rows if row.status == "pending_approval"]
    [decision] = [row for row in rows if row.actor_kind == "person"]
    assert _whole(ask) == _asked_to_override(slo_id=froze_on.id)
    result = {"approved": f"Deployment freeze overridden for {SERVICE}", "freeze-ended": ENDED}.get(decided)
    assert _whole(decision) == _decision(request, person, route, decided, result, slo_id=froze_on.id)
    runs = await _rows("lift_deployment_freeze")
    run_as = {"service": SERVICE, "actor_kind": "agent", "actor": "error-budget-agent", "operation": None}
    if decided == "approved":
        [run] = runs
        assert _whole(run) == {
            **run_as, "agent_id": "error-budget-agent", "action_type": "lift_deployment_freeze",
            "description": f"Override freeze for {SERVICE}", "input_data": {"service": SERVICE, "slo_id": froze_on.id},
            "output_data": _lifted(freeze), "status": "executed", "outcome": "executed", "outcome_detail": None,
            "approved_by": person,
        }
    elif decided == "freeze-ended":  # the freeze it was asked about ended: nothing lifted, as the agent's own ask
        [run] = runs
        assert _whole(run) == {
            **run_as, "agent_id": "error-budget-agent", "action_type": "lift_deployment_freeze",
            "description": f"Override freeze for {SERVICE}", "input_data": {"service": SERVICE, "slo_id": froze_on.id},
            "output_data": REFUSED_OUTPUT, "status": "failed", "outcome": "failed", "outcome_detail": ENDED,
            "approved_by": None,
        }
    else:
        assert runs == []
    assert sorted(await _listed_for(client, operator, froze_on, "override_deployment_freeze")) == sorted([
        (ask.id, "Asked to override a freeze"), (decision.id, _decided_label(decided, "override a freeze")),
    ])
    lifts = {"approved": "Lifted a freeze", "freeze-ended": "Tried to lift a freeze"}
    assert await _listed_for(client, operator, froze_on) == [(row.id, lifts[decided]) for row in runs]
    for action in ("lift_deployment_freeze", "override_deployment_freeze"):
        assert await _listed_for(client, operator, other, action) == []
    assert (await storage.get_approval(request.id)).params == {"service": SERVICE}
    assert "Failed to read the SLO" not in caplog.text


@either_order
@decisions
@routes
async def test_every_row_of_a_lift_asked_for_through_a_tool_names_the_slo_its_ask_named(
    tight_first, decided, route, with_tools, mcp, client, as_role, freeze_row_unread, caplog,
):
    """A person asks through /mcp to lift the freeze the agent recorded on checkout availability's 5%: its request
    keeps that SLO, read once as it's asked, beside the tool's params. The gate writes no row of asking. Approved,
    rejected, or approved once the freeze has ended: the person's row and the run's (none when rejected) name that
    SLO, so they're on availability's drill-down and not on latency's, and none reads it again. Only that changes."""
    froze_on, other = await _frozen_on(tight_first, _agent("auto-approve"))
    operator = await as_role(Role.OPERATOR)
    asked = await mcp.post("/mcp", json=LIFT_TOOL_CALL, headers=operator)
    assert json.loads(asked.json()["result"]["content"][0]["text"])["executed"] is False, asked.text
    [request] = await approval_workflow.list_pending()
    assert (request.params, request.ask_slo_id) == (LIFT_TOOL_PARAMS, froze_on.id)
    assert await _rows("lift_deploy_freeze") == []  # the gate writes no row of asking
    freeze_row_unread()
    if decided == "freeze-ended":
        await storage.lift_deploy_freeze(SERVICE, lifted_by="sam")

    person = await _decide(client, operator, request, route, decided != "rejected")

    rows = await _rows("lift_deploy_freeze")
    [decision] = [row for row in rows if row.actor_kind == "person"]
    result = {"approved": f"Deploy freeze lifted on {SERVICE}", "freeze-ended": ENDED}.get(decided)
    assert _whole(decision) == _decision(request, person, route, decided, result, slo_id=froze_on.id)
    runs = [row for row in rows if row.actor_kind == "agent"]
    run_as = {
        "agent_id": "error-budget-agent", "action_type": "lift_deploy_freeze",
        "description": f"Lift deploy freeze on {SERVICE}: Release train", "input_data": {**LIFT_TOOL_PARAMS, "slo_id": froze_on.id},
        "actor_kind": "agent", "actor": "error-budget-agent", "service": SERVICE, "operation": None, "approved_by": None,
    }
    if decided == "rejected":
        assert runs == []
    elif decided == "approved":  # the gate's handler records the lift, as any run of the tool's
        [run] = runs
        assert _whole(run) == {
            **run_as, "output_data": {
                "action_id": request.action_id, "action_type": "lift_deploy_freeze", "success": True, "message": result, "details": {},
            },
            "status": "executed", "outcome": "executed", "outcome_detail": None,
        }
    else:  # the freeze it was asked about ended: nothing lifted, as the agent's own ask
        [run] = runs
        assert _whole(run) == {
            **run_as, "output_data": REFUSED_OUTPUT, "status": "failed", "outcome": "failed", "outcome_detail": ENDED,
        }
    labels = {"approved": "Lifted a freeze", "freeze-ended": "Tried to lift a freeze"}
    assert sorted(await _listed_for(client, operator, froze_on, "lift_deploy_freeze")) == sorted([
        (decision.id, _decided_label(decided, "lift a freeze")), *((row.id, labels[decided]) for row in runs),
    ])
    assert await _listed_for(client, operator, other, "lift_deploy_freeze") == []
    assert (await storage.get_approval(request.id)).params == LIFT_TOOL_PARAMS
    assert "Failed to read the SLO" not in caplog.text


async def _replaced(other: SloDefinition, by: str = "error-budget-agent"):
    """The freeze on checkout ends, lifted by hand, and another starts: the agent's, naming ``other``, or one a person
    started (``by``), which the agent doesn't lift by itself (held_freezes). The newer one."""
    from agenttel_server.platform.audit import audit_logger
    from agenttel_server.platform.gate_scope import in_the_gate

    await storage.lift_deploy_freeze(SERVICE, lifted_by="sam")
    newer, _ = await storage.start_deploy_freeze(SERVICE, reason="r", started_by=by)
    if by == "error-budget-agent":
        with in_the_gate("error-budget-agent"):  # written by that freeze's own run, through the gate
            await audit_logger.log_action(  # the newer freeze's row (execute_freeze), naming its SLO
                agent_id="error-budget-agent", action_type="enforce_deployment_freeze", description="r",
                input_data={"service": SERVICE, "zone": "red", "budget_remaining": 0.05, "burn_rate": 3.1, "slo_id": other.id},
                output_data={"service": SERVICE, "freeze_active": True, "freeze_id": newer.id},
            )
    return newer


@pytest.mark.parametrize("asked", ["override", "tool"])
async def test_a_request_approved_once_another_freeze_replaced_its_own_lifts_nothing_and_names_the_slo_its_ask_named(
    asked, with_tools, mcp, client, as_role,
):
    """A person asks to override the freeze recorded on checkout availability's 5%, or to lift it through a tool, and
    before anyone decides, that freeze ends and the agent records another, naming checkout latency. A person's
    approval acts only on the freeze it was asked about, which the request kept: approved, nothing is lifted, so the
    newer freeze, which nobody was asked to lift, stays on, and the run's row says so, as the agent's own ask does
    once its freeze was replaced. Its row and the person's approval name the SLO the ask named, availability, as every
    row of the request does; the newer freeze's row alone names latency."""
    froze_on, other = await _frozen_on(True, _agent("auto-approve"))
    asked_about = await storage.get_active_deploy_freeze(SERVICE)
    operator = await as_role(Role.OPERATOR)
    if asked == "override":
        assert (await client.post(f"/api/error-budget/services/{SERVICE}/override", headers=operator)).status_code == 200
    else:
        assert (await mcp.post("/mcp", json=LIFT_TOOL_CALL, headers=operator)).status_code == 200
    [request] = await approval_workflow.list_pending()
    assert (request.ask_slo_id, request.ask_freeze_id) == (froze_on.id, asked_about.id)
    newer = await _replaced(other)

    person = await _decide(client, operator, request, "approvals", True)

    assert (await storage.get_active_deploy_freeze(SERVICE)).id == newer.id
    action = "lift_deployment_freeze" if asked == "override" else "lift_deploy_freeze"
    [run] = [row for row in await _rows(action) if row.actor_kind == "agent" and row.status != "pending_approval"]
    params = {"service": SERVICE} if asked == "override" else LIFT_TOOL_PARAMS
    assert _whole(run) == {
        "agent_id": "error-budget-agent", "action_type": action, "description": request.description,
        "input_data": {**params, "slo_id": froze_on.id}, "output_data": REFUSED_OUTPUT, "status": "failed",
        "actor_kind": "agent", "actor": "error-budget-agent", "service": SERVICE, "operation": None, "outcome": "failed",
        "outcome_detail": ENDED, "approved_by": None,
    }
    [decision] = [row for row in await _rows(request.action_type) if row.actor_kind == "person"]
    assert _whole(decision) == _decision(request, person, "approvals", "freeze-ended", ENDED, slo_id=froze_on.id)
    assert {row_id for row_id, _ in await _listed_for(client, operator, froze_on, action)} >= {run.id}
    assert {row_id for row_id, _ in await _listed_for(client, operator, froze_on, request.action_type)} >= {decision.id}
    for listed in (action, request.action_type):
        assert await _listed_for(client, operator, other, listed) == []
    [(newer_row, _)] = await _listed_for(client, operator, other, "enforce_deployment_freeze")
    assert newer_row not in {row_id for row_id, _ in await _listed_for(client, operator, froze_on, "enforce_deployment_freeze")}


# --- a person's approval acts only on the freeze it was asked about ---


async def _person_asks(asked: str, client, mcp, operator: dict[str, str]) -> ApprovalRequest:
    """A person asks to override the freeze on checkout (the API), or to lift it through the tool (/mcp): the request."""
    if asked == "override":
        assert (await client.post(f"/api/error-budget/services/{SERVICE}/override", headers=operator)).status_code == 200
    else:
        assert (await mcp.post("/mcp", json=LIFT_TOOL_CALL, headers=operator)).status_code == 200
    [request] = await approval_workflow.list_pending()
    return request


@pytest.mark.parametrize("asked", ["override", "tool"])
async def test_a_persons_request_keeps_the_freeze_it_was_asked_about_and_lifts_it_while_its_on(
    asked, with_tools, mcp, client, as_role,
):
    """A person's override, or a lift asked for through the tool, keeps the freeze on checkout as it's asked, with the
    SLO it named, from one read (ask_slo), beside params that stay the person's. Approved while that freeze is still on,
    the agent lifts it, as before, and the request reads as run."""
    froze_on, _ = await _frozen_on(True, _agent("auto-approve"))
    freeze = await storage.get_active_deploy_freeze(SERVICE)
    operator = await as_role(Role.OPERATOR)

    request = await _person_asks(asked, client, mcp, operator)

    kept = await storage.get_approval(request.id)
    assert (kept.ask_freeze_id, kept.ask_slo_id, "freeze_id" in kept.params) == (freeze.id, froze_on.id, False)
    await _decide(client, operator, request, "approvals", True)
    assert await storage.get_active_deploy_freeze(SERVICE) is None
    [lifted] = [f for f in await storage.list_deploy_freezes_since(freeze.started_at) if f.id == freeze.id]
    assert lifted.lifted_by == "error-budget-agent"
    assert (await storage.get_approval(request.id)).execution_status == "executed"


@pytest.mark.parametrize("asked", ["override", "tool"])
async def test_an_approved_persons_request_lifts_its_kept_freeze_from_the_run_not_a_read_of_the_request(
    asked, with_tools, mcp, client, as_role, monkeypatch,
):
    """The approval hands the run the freeze its request kept (AgentAction.ask_freeze_id), as it hands it the SLO its
    ask named, so the run never reads the request again to find it. Before, it read the request by the action's id,
    and a read that found none fell back to lifting whatever freeze was on: approved once another freeze replaced the
    one asked about, with that read finding nothing, the newer freeze, which nobody was asked to lift, was lifted. Now
    nothing is: the newer freeze stays on, and the run's row reads as any lift approved too late does."""
    froze_on, other = await _frozen_on(True, _agent("auto-approve"))
    asked_about = await storage.get_active_deploy_freeze(SERVICE)
    operator = await as_role(Role.OPERATOR)
    request = await _person_asks(asked, client, mcp, operator)
    assert request.ask_freeze_id == asked_about.id
    newer = await _replaced(other)
    handed: list[str | None] = []
    run = with_tools.execute

    async def executing(action):
        handed.append(getattr(action, "ask_freeze_id", None))
        return await run(action)

    monkeypatch.setitem(approval_module._EXECUTORS, with_tools.id, executing)
    by_action, gone = storage.get_approval_by_action_id, {"from": False}

    async def reading(*args, **kwargs):  # from the approval on, a read of the request by its action's id finds none
        return None if gone["from"] else await by_action(*args, **kwargs)

    resolve = storage.resolve_pending_approval

    async def resolving(*args, **kwargs):
        out = await resolve(*args, **kwargs)
        gone["from"] = True
        return out

    monkeypatch.setattr(storage, "get_approval_by_action_id", reading)
    monkeypatch.setattr(storage, "resolve_pending_approval", resolving)

    await _decide(client, operator, request, "approvals", True)

    assert (await storage.get_active_deploy_freeze(SERVICE)).id == newer.id
    assert handed == [asked_about.id]
    action = "lift_deployment_freeze" if asked == "override" else "lift_deploy_freeze"
    [run_row] = [row for row in await _rows(action) if row.actor_kind == "agent" and row.status != "pending_approval"]
    assert (run_row.status, run_row.outcome_detail, run_row.output_data) == ("failed", ENDED, REFUSED_OUTPUT)
    assert run_row.input_data["slo_id"] == froze_on.id
    assert (await storage.get_approval(request.id)).execution_result == ENDED


@pytest.mark.parametrize("status", ["pending_approval", "skipped", "denied", "executed", "failed"])
async def test_the_override_apis_result_is_there_on_every_status_and_null_where_the_action_has_no_words(
    status, registered, client, as_role, monkeypatch,
):
    """The override API answers one shape: ``result`` on every approval_status, the action's result in its words, and
    null where the action has none yet, never an empty string."""
    operator = await as_role(Role.OPERATOR)

    async def decided(action):
        action.status = status
        return action

    monkeypatch.setattr(registered, "act_for_person", decided)
    resp = await client.post(f"/api/error-budget/services/{SERVICE}/override", headers=operator)
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert (data["approval_status"], "result" in data, data["result"]) == (status, True, None)

    async def worded(action):
        action.status, action.result = status, "Some words"
        return action

    monkeypatch.setattr(registered, "act_for_person", worded)
    data = (await client.post(f"/api/error-budget/services/{SERVICE}/override", headers=operator)).json()["data"]
    assert (data["approval_status"], data["result"]) == (status, "Some words")


@pytest.mark.parametrize("replaced", ["before-its-read", "between-its-read-and-the-lift"])
async def test_the_agents_ask_lifts_nothing_when_its_freeze_is_replaced_as_its_approved(
    replaced, registered, client, as_role, monkeypatch,
):
    """The agent's own ask reads the freeze on the service when it's approved, then lifts it only while it's still
    that one, in the same step as the lift (_lift_only): replaced before that read, or between the read and the lift,
    nothing is lifted, and the newer freeze, which nobody was asked to lift, stays on. The run reads as refused, naming
    the ask's SLO, and its output as any lift's approved too late: freeze_active false, about the freeze it asked
    about, though the service is frozen."""
    froze_on, other, freeze, request = await _asks_to_lift(registered)
    newer = await _replaced(other)
    read = storage.get_active_deploy_freeze

    async def as_read_just_before(service: str):  # the run's read sees the freeze it asked about, still on
        return freeze if service == SERVICE else await read(service)

    if replaced == "between-its-read-and-the-lift":
        monkeypatch.setattr(storage, "get_active_deploy_freeze", as_read_just_before)

    await _decide(client, await as_role(Role.OPERATOR), request, "approvals", True)

    assert (await read(SERVICE)).id == newer.id
    [run] = [row for row in await _rows("lift_deploy_freeze") if row.outcome == "failed"]
    assert (run.input_data, run.outcome_detail) == ({**request.params, "slo_id": froze_on.id}, ENDED)
    assert run.output_data == REFUSED_OUTPUT
    assert run.description == f"Lift the deployment freeze on {SERVICE}?"  # its question: the approver's words only once it lifted
    assert (await storage.get_approval(request.id)).execution_result == ENDED


async def test_the_agents_ask_names_the_slo_of_the_freeze_it_asks_about_never_a_newer_ones(registered, monkeypatch):
    """The agent decides to ask about the freeze on checkout, and before its request is made another freeze, naming
    the service's other SLO, replaces it. The ask names the freeze it read in its params, and the SLO it keeps is read
    from that freeze alone, as the two come from one read: the newer freeze's isn't its, so it names none, never the
    newer freeze's SLO."""
    from agenttel_server.agents.error_budget.service_budgets import freeze_slo

    real = registered.act
    newer: dict[str, object] = {}

    async def act(action):
        if action.action_type == "lift_deploy_freeze" and not newer:
            named = await freeze_slo(await storage.get_active_deploy_freeze(SERVICE))
            [other_slo] = [slo for slo in await storage.list_slos(service_name=SERVICE) if slo.id != named]
            newer["freeze"], newer["slo"] = await _replaced(other_slo), other_slo.id
        return await real(action)

    monkeypatch.setattr(registered, "act", act)

    froze_on, other, freeze, request = await _asks_to_lift(registered)

    assert newer["slo"] == other.id
    assert (request.params["freeze_id"], request.ask_slo_id) == (freeze.id, None)
    assert request.ask_freeze_id is None  # its params name its freeze


@pytest.mark.parametrize("asked", ["override", "tool"])
@pytest.mark.parametrize("how", ["ended", "replaced", "budget-red"])
async def test_a_persons_request_closes_once_the_freeze_it_was_asked_about_ends(
    asked, how, with_tools, mcp, client, as_role,
):
    """While a person's override or lift through the tool waits, the freeze it was asked about ends (lifted by hand), or
    a person's freeze replaces it: the agent closes it, as it closes its own ask, so nobody is asked to approve the lift
    of a freeze that's gone, and the close's row names the SLO its ask named. The newer freeze stays on. A red budget
    leaves it waiting: it rests on the person's reason, not on a budget."""
    froze_on, other = await _frozen_on(True, _agent("auto-approve"))
    operator = await as_role(Role.OPERATOR)
    request = await _person_asks(asked, client, mcp, operator)
    newer = None
    if how == "ended":
        await storage.lift_deploy_freeze(SERVICE, lifted_by="sam")
    elif how == "replaced":
        newer = await _replaced(other, by="u-ops")
    else:
        await _left(froze_on, 0.0)

    await _cycle(with_tools)

    kept = await storage.get_approval(request.id)
    closes = await _rows("close_lift_request")
    if how == "budget-red":
        assert (kept.status.value, closes) == ("pending", [])
        return
    assert (kept.status.value, kept.closed_reason) == ("expired", "freeze already ended")
    [close] = closes
    assert _whole(close) == {
        "agent_id": "error-budget-agent", "action_type": "close_lift_request",
        "description": f"Closed the request to lift the freeze on {SERVICE}: freeze already ended",
        "input_data": {"service": SERVICE, "approval_id": request.id, "slo_id": froze_on.id},
        "output_data": {"approval_id": request.id, "closed_reason": "freeze already ended"}, "status": "executed",
        "actor_kind": "agent", "actor": "error-budget-agent", "service": SERVICE, "operation": None, "outcome": "executed",
        "outcome_detail": None, "approved_by": None,
    }
    assert await _listed_for(client, operator, froze_on, "close_lift_request") == [(close.id, "Closed a request to lift a freeze")]
    assert await _listed_for(client, operator, other, "close_lift_request") == []
    if newer is not None:
        assert (await storage.get_active_deploy_freeze(SERVICE)).id == newer.id


@pytest.mark.parametrize("asked", ["override", "tool"])
async def test_under_record_only_the_close_of_a_persons_request_it_would_have_made_names_the_slo_its_ask_named(
    asked, with_tools, mcp, client, as_role,
):
    """The agent's policy is record-only by the time the freeze a person's request was asked about ends: the close it
    would have made is recorded, naming the SLO the ask named, and the request waits, as its own ask does."""
    froze_on, other = await _frozen_on(True, _agent("auto-approve"))
    operator = await as_role(Role.OPERATOR)
    request = await _person_asks(asked, client, mcp, operator)
    await storage.lift_deploy_freeze(SERVICE, lifted_by="sam")

    await _cycle(_agent("record-only"))

    assert (await storage.get_approval(request.id)).status.value == "pending"
    [close] = await _rows("close_lift_request")
    assert (close.status, close.input_data) == ("skipped", {
        "service": SERVICE, "approval_id": request.id, "closed_reason": "freeze already ended", "slo_id": froze_on.id,
        "budget_remaining": 0.4,
    })
    assert await _listed_for(client, operator, other, "close_lift_request") == []


@pytest.mark.parametrize("asked", ["override", "tool"])
async def test_a_request_saved_before_requests_kept_their_freeze_lifts_whatever_is_on_as_before(
    asked, with_tools, client, as_role,
):
    """A request saved before requests kept the freeze they were asked about keeps none (ask_freeze_id null), and keeps
    the behaviour it was saved under: the agent doesn't close it when its freeze ends, and approved once another freeze
    replaced it, it lifts the freeze on by then."""
    _, other = await _frozen_on(True, _agent("auto-approve"))
    params = {"service": SERVICE} if asked == "override" else LIFT_TOOL_PARAMS
    old = ApprovalRequest(
        id=str(uuid.uuid4()), agent_id="error-budget-agent", action_id=str(uuid.uuid4()),
        action_type="override_deployment_freeze" if asked == "override" else "lift_deploy_freeze",
        description=f"Override freeze for {SERVICE}" if asked == "override" else f"Lift deploy freeze on {SERVICE}: Release train",
        reasoning="r", params=params,
    )
    await storage.save_approval(old)
    assert (await storage.get_approval(old.id)).ask_freeze_id is None
    await _replaced(other, by="u-ops")
    await _cycle(with_tools)
    assert (await storage.get_approval(old.id)).status.value == "pending"

    await _decide(client, await as_role(Role.OPERATOR), old, "approvals", True)

    assert await storage.get_active_deploy_freeze(SERVICE) is None
    assert (await storage.get_approval(old.id)).execution_status == "executed"


# --- a person's lift reads the freeze once, before policy: with none on, or a read that fails, it asks nobody ---

# The policy a person's override or lift through the tool meets: the default, which asks a person; record-only; one
# that refuses it; one that runs it at once
policies = pytest.mark.parametrize("policy", ["asks", "record-only", "refuses", "runs-at-once"])
# The rows a person's lift can write: the override's (its ask, or its row when nobody is asked), an override's run, and
# the tool's (the gate's)
LIFT_ROW_TYPES = ("override_deployment_freeze", "lift_deployment_freeze", "lift_deploy_freeze")


@pytest.fixture
def sent(monkeypatch):
    """The subjects of the notices that go out, from the approval workflow's or an agent's."""
    from agenttel_server.platform.notifications import IN_APP, notification_service

    subjects: list[str] = []

    async def send(**kwargs):
        subjects.append(kwargs.get("subject"))

    async def send_alert(alert, **_):
        subjects.append(alert.owed(IN_APP).subject)

    monkeypatch.setattr(notification_service, "send", send)
    monkeypatch.setattr(notification_service, "send_alert", send_alert)
    return subjects


async def _under(policy: str, asked: str, monkeypatch) -> None:
    """A person's ``asked`` (override or tool) meets ``policy``: the agent's saved record-only, or the policy engine's
    own decision for its action type, as a tenant's override of it would be."""
    from agenttel_server.core.policy import PolicyDecision, policy_engine
    from agenttel_server.models.agent import AgentConfig
    from agenttel_server.platform.context import get_tenant_id

    if policy == "record-only":
        await storage.save_agent_settings(get_tenant_id(), "error-budget-agent", AgentConfig(policy="record-only"), "sam")
    elif policy != "asks":
        action_type = "override_deployment_freeze" if asked == "override" else "lift_deploy_freeze"
        decision = PolicyDecision.DENY if policy == "refuses" else PolicyDecision.AUTO_APPROVE
        monkeypatch.setitem(policy_engine._overrides, action_type, decision)


async def _person_answered(asked: str, client, mcp, operator: dict[str, str]):
    """A person asks to override the freeze on checkout (the API) or to lift it through the tool (/mcp): the API's
    answer's data; the tool's error, or else its answer."""
    if asked == "override":
        resp = await client.post(f"/api/error-budget/services/{SERVICE}/override", headers=operator)
        assert resp.status_code == 200, resp.text
        return resp.json()["data"]
    resp = await mcp.post("/mcp", json=LIFT_TOOL_CALL, headers=operator)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    return body["error"]["message"] if "error" in body else json.loads(body["result"]["content"][0]["text"])


async def _lift_rows() -> list[AuditEntry]:
    return [row for action_type in LIFT_ROW_TYPES for row in await _rows(action_type)]


@pytest.fixture
def lifts_tried(monkeypatch):
    """Each lift of a freeze anything tries, by service: none, when nothing runs."""
    lift, tried = storage.lift_deploy_freeze, []

    async def lifting(service: str, *args, **kwargs):
        tried.append(service)
        return await lift(service, *args, **kwargs)

    monkeypatch.setattr(storage, "lift_deploy_freeze", lifting)
    return tried


def _refused(asked: str, why: str, row: AuditEntry, person: str) -> dict[str, object]:
    """The one row of a person's lift refused before policy, ``why``: the row its run would write lifting nothing,
    naming no SLO. An override's is a lift's (execute_lift_freeze, or the run that raised), the tool's the gate's,
    theirs (_execute_action), whose action id only the row says."""
    unfrozen = why == NOT_FROZEN.format(service=SERVICE)
    if asked == "override":
        return {
            "agent_id": "error-budget-agent", "action_type": "lift_deployment_freeze",
            "description": f"Override freeze for {SERVICE}", "input_data": {"service": SERVICE},
            "output_data": {"service": SERVICE, "freeze_active": False, "result": why} if unfrozen else {"result": why},
            "status": "failed", "actor_kind": "agent", "actor": "error-budget-agent", "service": SERVICE,
            "operation": None, "outcome": "failed", "outcome_detail": why, "approved_by": None,
        }
    return {
        "agent_id": "error-budget-agent", "action_type": "lift_deploy_freeze",
        "description": f"Lift deploy freeze on {SERVICE}: Release train", "input_data": LIFT_TOOL_PARAMS,
        "output_data": {
            "action_id": row.output_data.get("action_id"), "action_type": "lift_deploy_freeze", "success": False,
            "message": why, "details": {},
        },
        "status": "failed", "actor_kind": "person", "actor": person, "service": SERVICE, "operation": None,
        "outcome": "failed", "outcome_detail": why, "approved_by": None,
    }


def _answered_refused(asked: str, answer, why: str) -> None:
    """The override API answers failed, with ``why`` as its result; the tool an error with ``why``."""
    if asked == "override":
        assert answer == {"service": SERVICE, "approval_status": "failed", "action_id": answer["action_id"], "result": why}
        assert answer["action_id"]
    else:
        assert answer == why


@pytest.mark.parametrize("asked", ["override", "tool"])
@policies
async def test_a_persons_lift_with_no_freeze_on_asks_nobody_whatever_its_policy(
    asked, policy, with_tools, mcp, client, as_role, monkeypatch, sent, lifts_tried,
):
    """Asked while checkout isn't frozen, a person's override or lift through the tool reads the freeze once, before
    policy, so every policy gives the same answer: nobody is asked, nothing runs, no notice goes out, and no row says
    it would have or that policy refused it. Its one row is the one a run that found nothing to lift writes, naming
    no SLO, so it's on every SLO's drill-down of the service, "Tried to lift a freeze", "checkout wasn't frozen",
    though an earlier freeze's row named one. The override API answers failed with those words as its result, the
    tool an error with them."""
    froze_on, other = await _frozen_on(True, _agent("auto-approve"))
    await storage.lift_deploy_freeze(SERVICE, lifted_by="sam")
    operator = await as_role(Role.OPERATOR)
    person = (await client.get("/api/auth/me", headers=operator)).json()["username"]
    await _under(policy, asked, monkeypatch)
    sent.clear()
    lifts_tried.clear()

    answer = await _person_answered(asked, client, mcp, operator)

    unfrozen = NOT_FROZEN.format(service=SERVICE)
    _answered_refused(asked, answer, unfrozen)
    [row] = await _lift_rows()
    assert _whole(row) == _refused(asked, unfrozen, row, person)
    assert (await approval_workflow.list_all(), sent, lifts_tried) == ([], [], [])
    for slo in (froze_on, other):
        assert await _listed_for(client, operator, slo, row.action_type) == [(row.id, "Tried to lift a freeze")]
    assert await storage.get_active_deploy_freeze(SERVICE) is None


@pytest.mark.parametrize("asked", ["override", "tool"])
@policies
@pytest.mark.parametrize("fails", ["freeze", "read"])
async def test_a_persons_lift_whose_read_of_the_freeze_fails_asks_nobody_whatever_its_policy(
    asked, policy, fails, with_tools, mcp, client, as_role, monkeypatch, sent, lifts_tried, caplog,
):
    """Checkout is frozen, but as a person asks to override it or lift it through the tool, the read of the freeze made
    before policy fails: in the store, or the read itself raising, as a bug in it would. Whatever its policy, nobody
    is asked, nothing runs and no notice goes out: it can't keep a freeze it couldn't read, and lifting whatever is
    on once approved could lift one that began since. Its one row is its run's that failed, "The action failed",
    naming no SLO, and the failure is logged. The override API answers failed with those words, the tool an error."""
    from agenttel_server.agents.error_budget import service_budgets

    froze_on, other = await _frozen_on(True, _agent("auto-approve"))
    freeze = await storage.get_active_deploy_freeze(SERVICE)
    operator = await as_role(Role.OPERATOR)
    person = (await client.get("/api/auth/me", headers=operator)).json()["username"]
    await _under(policy, asked, monkeypatch)
    read, down_now = storage.get_active_deploy_freeze, {"now": True}

    async def down(*args, **kwargs):  # the store's read, down while the person asks
        if down_now["now"]:
            raise ConnectionError("postgres down")
        return await read(*args, **kwargs)

    async def raising(*_args, **_kwargs):
        raise ConnectionError("postgres down")

    if fails == "freeze":
        monkeypatch.setattr(storage, "get_active_deploy_freeze", down)
    else:
        monkeypatch.setattr(service_budgets, "asked_freeze", raising)
    sent.clear()
    lifts_tried.clear()

    answer = await _person_answered(asked, client, mcp, operator)

    down_now["now"] = False
    _answered_refused(asked, answer, ACTION_FAILED_MESSAGE)
    [row] = await _lift_rows()
    assert _whole(row) == _refused(asked, ACTION_FAILED_MESSAGE, row, person)
    assert (await approval_workflow.list_all(), sent, lifts_tried) == ([], [], [])
    for slo in (froze_on, other):
        assert row.id in {row_id for row_id, _ in await _listed_for(client, operator, slo, row.action_type)}
    assert (await storage.get_active_deploy_freeze(SERVICE)).id == freeze.id
    action_type = "override_deployment_freeze" if asked == "override" else "lift_deploy_freeze"
    logged = {
        "freeze": f"Failed to read the SLO the freeze on {SERVICE} named: postgres down",
        "read": f"Failed to read the SLO error-budget-agent's request ({action_type}) names",
    }[fails]
    assert caplog.text.count(logged) == 1


@pytest.mark.parametrize("asked", ["override", "tool"])
@policies
async def test_a_persons_lift_keeps_the_freeze_it_read_before_policy_and_reads_it_once(
    asked, policy, with_tools, mcp, client, as_role, monkeypatch, sent,
):
    """With checkout frozen, a person's override or lift through the tool reads the freeze once, before its policy
    decides, and that read is what's kept, never read again: its request keeps that freeze and the SLO it named, and
    the row of one only recorded or refused names that SLO. Run at once, it lifts the freeze, as before. Its answer
    says what happened, the override API's in approval_status and result; the tool's, refused by its policy, is the
    error "Denied by policy", as nobody is asked."""
    from agenttel_server.agents.error_budget import service_budgets
    from agenttel_server.core.policy import policy_engine

    froze_on, other = await _frozen_on(True, _agent("auto-approve"))
    freeze = await storage.get_active_deploy_freeze(SERVICE)
    operator = await as_role(Role.OPERATOR)
    await _under(policy, asked, monkeypatch)
    order: list[str] = []
    asked_freeze, evaluate, evaluate_full = service_budgets.asked_freeze, policy_engine.evaluate, policy_engine.evaluate_full

    async def reading(*args, **kwargs):
        order.append("read")
        return await asked_freeze(*args, **kwargs)

    def deciding(decide):
        def decided(*args, **kwargs):
            order.append("policy")
            return decide(*args, **kwargs)
        return decided

    monkeypatch.setattr(service_budgets, "asked_freeze", reading)
    monkeypatch.setattr(policy_engine, "evaluate", deciding(evaluate))
    monkeypatch.setattr(policy_engine, "evaluate_full", deciding(evaluate_full))
    sent.clear()

    answer = await _person_answered(asked, client, mcp, operator)

    assert order == ["read", "policy"]
    lifted = policy == "runs-at-once"
    requests = await approval_workflow.list_all()
    if policy == "asks":
        [request] = requests
        assert (request.ask_freeze_id, request.ask_slo_id) == (freeze.id, froze_on.id)
        assert sent == [request.description]
    else:
        assert requests == []
        assert sent == ([f"Deployment freeze lifted on {SERVICE}"] if lifted and asked == "override" else [])
    unasked = [row for row in await _lift_rows() if row.status in ("skipped", "denied")]
    if policy in ("record-only", "refuses"):
        [row] = unasked
        assert row.status == ("skipped" if policy == "record-only" else "denied")
        assert row.input_data == {**(LIFT_TOOL_PARAMS if asked == "tool" else {"service": SERVICE}), "slo_id": froze_on.id}
    else:
        assert unasked == []
    assert (await storage.get_active_deploy_freeze(SERVICE) is None) is lifted
    if asked == "override":
        status = {"asks": "pending_approval", "record-only": "skipped", "refuses": "denied", "runs-at-once": "executed"}[policy]
        assert (answer["approval_status"], bool(answer["result"])) == (status, True)
        if lifted:
            assert answer["result"] == f"Deployment freeze overridden for {SERVICE}"
    elif policy == "refuses":
        assert answer == "Denied by policy"
    else:
        assert (answer["executed"], answer["recorded_only"]) == (lifted, policy == "record-only")


@pytest.mark.parametrize("asked", ["override", "tool"])
async def test_a_persons_request_reads_and_lifts_only_its_own_tenants_freeze(asked, with_tools, mcp, client, as_role):
    """Another tenant has checkout frozen too, its freeze's row naming an SLO of its own. Asked while this tenant's
    checkout isn't frozen, a person's override or lift through the tool finds none, the other tenant's unread, so it
    asks nobody: "checkout wasn't frozen". Asked once this tenant's is on, it keeps that one and the SLO it named;
    approved once it ended, nothing is lifted, and the other tenant's freeze stays on."""
    from agenttel_server.platform.audit import audit_logger
    from agenttel_server.platform.context import get_tenant_id, set_tenant_id

    mine, theirs = get_tenant_id(), f"test_{uuid.uuid4().hex}"
    set_tenant_id(theirs)
    try:
        their_slo = await _slo()
        their_freeze, _ = await storage.start_deploy_freeze(SERVICE, reason="r", started_by="error-budget-agent")
        await audit_logger.log_action(
            agent_id="error-budget-agent", action_type="enforce_deployment_freeze", description="r",
            input_data={"service": SERVICE, "zone": "red", "budget_remaining": 0.05, "slo_id": their_slo.id},
            output_data={"service": SERVICE, "freeze_active": True, "freeze_id": their_freeze.id},
        )
    finally:
        set_tenant_id(mine)
    operator = await as_role(Role.OPERATOR)

    answer = await _person_answered(asked, client, mcp, operator)
    _answered_refused(asked, answer, NOT_FROZEN.format(service=SERVICE))
    assert await approval_workflow.list_all() == []
    froze_on, _ = await _frozen_on(True, _agent("auto-approve"))
    freeze = await storage.get_active_deploy_freeze(SERVICE)
    request = await _person_asks(asked, client, mcp, operator)
    assert (request.ask_freeze_id, request.ask_slo_id) == (freeze.id, froze_on.id)
    await storage.lift_deploy_freeze(SERVICE, lifted_by="sam")

    await _decide(client, operator, request, "approvals", True)

    assert (await storage.get_approval(request.id)).execution_result == ENDED
    set_tenant_id(theirs)
    try:
        assert (await storage.get_active_deploy_freeze(SERVICE)).id == their_freeze.id
    finally:
        set_tenant_id(mine)


async def test_a_lift_through_a_tool_that_runs_at_once_names_the_slo_its_freeze_named(
    with_tools, mcp, client, as_role, monkeypatch,
):
    """Under a policy that lets the tool lift at once, nothing is asked, and the person's own row, written as it lifts,
    names the SLO the freeze named, read once it lifts. Only that changes."""
    from agenttel_server.core.policy import PolicyDecision, policy_engine

    froze_on, other = await _frozen_on(True, _agent("auto-approve"))
    monkeypatch.setitem(policy_engine._overrides, "lift_deploy_freeze", PolicyDecision.AUTO_APPROVE)
    operator = await as_role(Role.OPERATOR)
    person = (await client.get("/api/auth/me", headers=operator)).json()["username"]

    resp = await mcp.post("/mcp", json=LIFT_TOOL_CALL, headers=operator)

    answer = json.loads(resp.json()["result"]["content"][0]["text"])
    assert answer["executed"] is True, resp.text
    [run] = await _rows("lift_deploy_freeze")
    assert _whole(run) == {
        "agent_id": "error-budget-agent", "action_type": "lift_deploy_freeze",
        "description": f"Lift deploy freeze on {SERVICE}: Release train",
        "input_data": {**LIFT_TOOL_PARAMS, "slo_id": froze_on.id},
        "output_data": {
            "action_id": answer["action_id"], "action_type": "lift_deploy_freeze", "success": True,
            "message": f"Deploy freeze lifted on {SERVICE}", "details": {},
        },
        "status": "executed", "actor_kind": "person", "actor": person, "service": SERVICE,
        "operation": None, "outcome": "executed", "outcome_detail": None, "approved_by": None,
    }
    assert await _listed_for(client, operator, froze_on, "lift_deploy_freeze") == [(run.id, "Lifted a freeze")]
    assert await _listed_for(client, operator, other, "lift_deploy_freeze") == []


async def _asks_to_lift(agent: ErrorBudgetAgent, froze_first: bool = True, freeze_named: bool = True):
    """Frozen by the agent while checkout availability counted what it served, now counting every span: the agent
    asks a person whether to lift. The SLO the freeze named, or would have, is made first or second. (That SLO, the
    other, the freeze, the request.)"""
    froze_on, other, freeze = await _frozen_while_served(froze_first, freeze_named)
    await _cycle(agent)
    [ask] = [a for a in await storage.list_approvals(status="pending") if a.action_type == "lift_deploy_freeze"]
    return froze_on, other, freeze, ask


async def _frozen_while_served(froze_first: bool = True, freeze_named: bool = True):
    """_asks_to_lift's freeze, before the agent's cycle that asks: (the SLO it named, the other, the freeze)."""
    from agenttel_server.platform.audit import audit_logger

    first, second = await _slo(), await _slo()
    froze_on, other = (first, second) if froze_first else (second, first)
    await storage.save_slo_budget(SloBudget(
        slo_id=froze_on.id, budget_remaining=0.9, burn_rate=0.5, bad=10.0, total=100_000.0, allowed_bad=100.0,
        sli_set=SliSet.ALL, entry_lookback_days=7,
    ))
    freeze, _ = await storage.start_deploy_freeze(
        SERVICE, reason="r", started_by="error-budget-agent", sli_sets={froze_on.id: "served"},
    )
    await audit_logger.log_action(  # the row of the agent's freeze (execute_freeze), naming its SLO since freezes do
        agent_id="error-budget-agent", action_type="enforce_deployment_freeze", description="r",
        input_data={
            "service": SERVICE, "zone": "red", "budget_remaining": 0.05, "burn_rate": 3.1,
            **({"slo_id": froze_on.id} if freeze_named else {}),
        },
        output_data={"service": SERVICE, "freeze_active": True, "freeze_id": freeze.id},
    )
    return froze_on, other, freeze


def _agents_ask(request, **named: object) -> dict[str, object]:
    """The row saying the agent asked a person whether to lift (ErrorBudgetAgent.act), but for its id and time."""
    return {
        "agent_id": "error-budget-agent", "action_type": "lift_deploy_freeze",
        "description": f"Lift the deployment freeze on {SERVICE}?", "input_data": {**request.params, **named},
        "output_data": {}, "status": "pending_approval", "actor_kind": "agent", "actor": "error-budget-agent",
        "service": SERVICE, "operation": None, "outcome": "pending", "outcome_detail": "Waiting for approval",
        "approved_by": None,
    }


@either_order
@decisions
@routes
async def test_every_row_of_the_agents_ask_to_lift_names_the_slo_its_ask_named(
    tight_first, decided, route, registered, client, as_role, freeze_row_unread, caplog,
):
    """The agent asks a person whether to lift (``_asks_to_lift``), with the SLO its freeze named made first or second:
    its request keeps that SLO, read once as it asks, and its params still name none. Approved, rejected, or approved
    once the freeze has ended, so its run lifts nothing: the row of the ask, the person's and the run's (none when
    rejected) name that SLO, so they're on its drill-down and not on the other's, and none reads it again. Only that
    changes."""
    froze_on, other, freeze, request = await _asks_to_lift(registered, tight_first)
    assert (request.ask_slo_id, "slo_id" in request.params) == (froze_on.id, False)
    operator = await as_role(Role.OPERATOR)
    freeze_row_unread()
    if decided == "freeze-ended":
        await storage.lift_deploy_freeze(SERVICE, lifted_by="sam")

    person = await _decide(client, operator, request, route, decided != "rejected")

    rows = await _rows("lift_deploy_freeze")
    [ask] = [row for row in rows if row.status == "pending_approval"]
    [decision] = [row for row in rows if row.actor_kind == "person"]
    runs = [row for row in rows if row.actor_kind == "agent" and row.id != ask.id]
    assert _whole(ask) == _agents_ask(request, slo_id=froze_on.id)
    ended = agent_module.LIFT_ASK_FREEZE_ENDED.format(service=SERVICE)
    result = {"approved": f"Deployment freeze lifted on {SERVICE}", "freeze-ended": ended}.get(decided)
    assert _whole(decision) == _decision(request, person, route, decided, result, slo_id=froze_on.id)
    run_as = {
        "agent_id": "error-budget-agent", "action_type": "lift_deploy_freeze", "actor_kind": "agent",
        "actor": "error-budget-agent", "service": SERVICE, "operation": None,
    }
    if decided == "approved":
        [run] = runs
        assert _whole(run) == {
            **run_as, "description": f"Lifted the deployment freeze on {SERVICE}: approved by {person}.",
            "input_data": {**request.params, "slo_id": froze_on.id}, "output_data": _lifted(freeze),
            "status": "executed", "outcome": "executed", "outcome_detail": None, "approved_by": person,
        }
    elif decided == "freeze-ended":  # its output as any lift's whose freeze ended: freeze_active false
        [run] = runs
        assert _whole(run) == {
            **run_as, "description": f"Lift the deployment freeze on {SERVICE}?",
            "input_data": {**request.params, "slo_id": froze_on.id}, "output_data": REFUSED_OUTPUT,
            "status": "failed", "outcome": "failed", "outcome_detail": ended, "approved_by": None,
        }
    else:
        assert runs == []
    labels = {"approved": "Lifted a freeze", "freeze-ended": "Tried to lift a freeze"}
    assert sorted(await _listed_for(client, operator, froze_on, "lift_deploy_freeze")) == sorted([
        (ask.id, "Asked to lift a freeze"), (decision.id, _decided_label(decided, "lift a freeze")),
        *((row.id, labels[decided]) for row in runs),
    ])
    assert await _listed_for(client, operator, other, "lift_deploy_freeze") == []
    assert "Failed to read the SLO" not in caplog.text


@pytest.mark.parametrize("decided", ["approved", "rejected"])
async def test_the_agents_ask_to_lift_a_freeze_that_named_no_slo_names_none(decided, registered, client, as_role):
    """A freeze whose row named no SLO, recorded before freezes named theirs: the agent's ask to lift it keeps none, and
    its row, the person's and the run's name none, as before, so they're listed on every SLO of the service."""
    froze_on, other, _, request = await _asks_to_lift(registered, freeze_named=False)
    assert request.ask_slo_id is None
    operator = await as_role(Role.OPERATOR)

    await _decide(client, operator, request, "approvals", decided == "approved")

    rows = await _rows("lift_deploy_freeze")
    assert len(rows) == (3 if decided == "approved" else 2)
    assert [row.input_data for row in rows] == [request.params] * len(rows)
    for slo in (froze_on, other):
        assert {row_id for row_id, _ in await _listed_for(client, operator, slo, "lift_deploy_freeze")} == {row.id for row in rows}


@either_order
@pytest.mark.parametrize("why", ["freeze-ended", "budget-red"])
async def test_the_close_of_the_agents_ask_to_lift_names_the_slo_its_ask_named(
    tight_first, why, registered, client, as_role, freeze_row_unread, caplog,
):
    """The agent's ask waits, and then its freeze ends (a person lifts it) or the budget is red again: the agent closes
    it, and the close's row names the SLO its request kept for the ask, as every row of the request does, so it's on
    that SLO's drill-down with the ask and not on the other's. None reads it again. Only that changes."""
    froze_on, other, _, request = await _asks_to_lift(registered, tight_first)
    operator = await as_role(Role.OPERATOR)
    freeze_row_unread()
    if why == "freeze-ended":
        await storage.lift_deploy_freeze(SERVICE, lifted_by="sam")
        reason = "freeze already ended"
    else:
        await _left(froze_on, 0.0)
        reason = "budget fell to 10% or less"

    await _cycle(registered)

    assert (await storage.get_approval(request.id)).status.value == "expired"
    [close] = await _rows("close_lift_request")
    assert _whole(close) == {
        "agent_id": "error-budget-agent", "action_type": "close_lift_request",
        "description": f"Closed the request to lift the freeze on {SERVICE}: {reason}",
        "input_data": {"service": SERVICE, "approval_id": request.id, "slo_id": froze_on.id},
        "output_data": {"approval_id": request.id, "closed_reason": reason}, "status": "executed", "actor_kind": "agent",
        "actor": "error-budget-agent", "service": SERVICE, "operation": None, "outcome": "executed", "outcome_detail": None,
        "approved_by": None,
    }
    [ask] = [row for row in await _rows("lift_deploy_freeze") if row.status == "pending_approval"]
    assert await _listed_for(client, operator, froze_on, "close_lift_request") == [(close.id, "Closed a request to lift a freeze")]
    assert await _listed_for(client, operator, froze_on, "lift_deploy_freeze") == [(ask.id, "Asked to lift a freeze")]
    assert await _listed_for(client, operator, other, "close_lift_request") == []
    assert "Failed to read the SLO" not in caplog.text


async def test_under_record_only_the_close_of_the_agents_ask_it_would_have_made_names_the_slo_its_ask_named(
    registered, client, as_role,
):
    """The agent asked under a policy that asks, and its policy is record-only by the time the freeze ends: the close
    it would have made is recorded, naming the SLO the request kept for the ask, as a freeze request's would-have close
    names the SLO its request named, and the request waits."""
    froze_on, other, _, request = await _asks_to_lift(registered)
    operator = await as_role(Role.OPERATOR)
    await storage.lift_deploy_freeze(SERVICE, lifted_by="sam")

    await _cycle(_agent("record-only"))

    assert (await storage.get_approval(request.id)).status.value == "pending"
    [close] = await _rows("close_lift_request")
    assert (close.status, close.input_data) == ("skipped", {
        "service": SERVICE, "approval_id": request.id, "closed_reason": "freeze already ended", "budget_remaining": 0.9,
        "slo_id": froze_on.id,
    })
    assert await _listed_for(client, operator, froze_on, "close_lift_request") == [(close.id, "Would have closed a request to lift a freeze")]
    assert await _listed_for(client, operator, other, "close_lift_request") == []


async def test_the_close_of_the_agents_ask_to_lift_a_freeze_that_named_no_slo_names_none(registered, client, as_role):
    """A request that kept no SLO for its ask, as the agent's ask about a freeze whose row named none: its close names
    none, as before, and is listed on every SLO of the service."""
    froze_on, other, _, request = await _asks_to_lift(registered, freeze_named=False)
    assert request.ask_slo_id is None
    operator = await as_role(Role.OPERATOR)
    await storage.lift_deploy_freeze(SERVICE, lifted_by="sam")

    await _cycle(registered)

    [close] = await _rows("close_lift_request")
    assert close.input_data == {"service": SERVICE, "approval_id": request.id}
    for slo in (froze_on, other):
        assert await _listed_for(client, operator, slo, "close_lift_request") == [(close.id, "Closed a request to lift a freeze")]


# --- an ask nobody is asked: only recorded, or refused by its policy ---

# How each asks nobody, and its row's label: a person's override under a record-only policy, or one its policy
# refuses; the agent's own ask, the same two; a lift through the tool, the same two (the gate's row)
UNASKED = {
    "override-recorded": ("override_deployment_freeze", "skipped", "Would have overridden a freeze"),
    "override-refused": ("override_deployment_freeze", "denied", "Tried to override a freeze"),
    "its-ask-recorded": ("lift_deploy_freeze", "skipped", "Would have lifted a freeze"),
    "its-ask-refused": ("lift_deploy_freeze", "denied", "Tried to lift a freeze"),
    "tool-recorded": ("lift_deploy_freeze", "skipped", "Would have lifted a freeze"),
    "tool-refused": ("lift_deploy_freeze", "denied", "Tried to lift a freeze"),
}


async def _asks_nobody(how: str, client, mcp, operator: dict[str, str], monkeypatch) -> tuple[AuditEntry, dict]:
    """The one row of an ask, ``how`` (UNASKED), that asks nobody, with the freeze as the caller left it, and the row
    it is but for its id and time (_whole) and the SLO it names: its params as the ask was made, and its words."""
    from agenttel_server.core.policy import PolicyDecision, policy_engine
    from agenttel_server.models.agent import AgentConfig
    from agenttel_server.platform.context import get_tenant_id
    from agenttel_server.platform.policy import RECORDED_ONLY_RESULT

    action_type, status, _ = UNASKED[how]
    if how.endswith("-recorded") and not how.startswith("its-ask"):  # the API and the gate read the saved policy
        await storage.save_agent_settings(get_tenant_id(), "error-budget-agent", AgentConfig(policy="record-only"), "sam")
    if how.endswith("-refused"):
        monkeypatch.setitem(policy_engine._overrides, action_type, PolicyDecision.DENY)
    by = {"actor_kind": "agent", "actor": "error-budget-agent"}
    if how.startswith("override"):
        resp = await client.post(f"/api/error-budget/services/{SERVICE}/override", headers=operator)
        assert resp.status_code == 200, resp.text
        action_id, params, description = resp.json()["data"]["action_id"], {"service": SERVICE}, f"Override freeze for {SERVICE}"
    elif how.startswith("tool"):
        resp = await mcp.post("/mcp", json=LIFT_TOOL_CALL, headers=operator)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        # A refused lift's answer is an error, with no action id: its row has none either
        if status == "denied":
            assert body.get("error", {}).get("message") == "Denied by policy", body
            action_id = None
        else:
            action_id = json.loads(body["result"]["content"][0]["text"])["action_id"]
        params, description = LIFT_TOOL_PARAMS, f"Lift deploy freeze on {SERVICE}: Release train"
        by = {"actor_kind": "person", "actor": (await client.get("/api/auth/me", headers=operator)).json()["username"]}
    else:
        agent = _agent("record-only") if how.endswith("-recorded") else _agent()
        decided: list = []
        decide = agent.decide

        async def deciding(analysis):  # the ask as the agent decides it, its params as a real run's
            decided.extend(await decide(analysis))
            return decided

        monkeypatch.setattr(agent, "decide", deciding)
        await _cycle(agent)
        [ask] = [action for action in decided if action.action_type == action_type]
        action_id, params, description = ask.id, ask.params, f"Lift the deployment freeze on {SERVICE}?"
    assert await approval_workflow.list_pending() == []
    [row] = [row for row in await _rows(action_type) if row.status == status]
    recorded = status == "skipped"
    return row, {
        "agent_id": "error-budget-agent", "action_type": action_type, "description": description,
        "input_data": json.loads(json.dumps(params)),
        "output_data": {"action_id": action_id, "result": RECORDED_ONLY_RESULT} if recorded else {},
        "status": status, **by, "service": SERVICE, "operation": None, "outcome": status,
        "outcome_detail": None if recorded else "Denied by policy", "approved_by": None,
    }


@either_order
@pytest.mark.parametrize("how", list(UNASKED))
async def test_an_ask_nobody_is_asked_names_the_slo_of_the_freeze_on_its_service(
    tight_first, how, with_tools, mcp, client, as_role, monkeypatch,
):
    """A person's override or the agent's own ask that its policy only records or refuses, and a lift through the
    tool only recorded, ask nobody, so no request keeps the SLO its ask names: the row reads it as it's written,
    through the same read the ask would go through (ask_slo), the SLO of the freeze on checkout, availability, made
    first or second. So it's listed on availability's drill-down, as the request's rows would be, and not on
    latency's, in its own words. Nothing else of the row changes: the whole row is as it was, beside that SLO."""
    if how.startswith("its-ask"):
        froze_on, other, _ = await _frozen_while_served(tight_first)
    else:
        froze_on, other = await _frozen_on(tight_first, _agent("auto-approve"))
    operator = await as_role(Role.OPERATOR)

    row, unnamed = await _asks_nobody(how, client, mcp, operator, monkeypatch)

    assert _whole(row) == {**unnamed, "input_data": {**unnamed["input_data"], "slo_id": froze_on.id}}
    action_type, _, label = UNASKED[how]
    assert (row.id, label) in await _listed_for(client, operator, froze_on, action_type)
    assert await _listed_for(client, operator, other, action_type) == []
    assert await storage.get_active_deploy_freeze(SERVICE) is not None


@pytest.mark.parametrize(("how", "fails"), [("override-recorded", "freeze-row"), ("its-ask-recorded", "hook")])
async def test_an_ask_nobody_is_asked_is_recorded_naming_none_when_its_read_fails(
    how, fails, with_tools, mcp, client, as_role, monkeypatch, freeze_row_unread, caplog,
):
    """The read of the freeze's SLO fails: of the freeze's row, as a person's override only recorded reads it before
    policy, which finds the freeze all the same; or in the agent's hook itself, as its own ask only recorded is
    written. The row is written all the same, naming none, as a request whose read of the freeze's row fails is
    saved, and the failure is logged. (A person's lift whose read of the freeze fails asks nobody at all.)"""
    if how.startswith("its-ask"):
        await _frozen_while_served()
    else:
        await _frozen_on(True, _agent("auto-approve"))
    if fails == "freeze-row":
        freeze_row_unread()
    else:
        async def broken(_agent, _action_type, _params):
            raise ConnectionError("postgres down")

        monkeypatch.setattr(ErrorBudgetAgent, "ask_slo", broken)

    row, unnamed = await _asks_nobody(how, client, mcp, await as_role(Role.OPERATOR), monkeypatch)

    assert _whole(row) == unnamed
    assert "Failed to read the SLO" in caplog.text


@pytest.mark.parametrize("asked", ["override", "tool"])
@pytest.mark.parametrize("decided", ["approved", "rejected"])
async def test_a_lift_of_a_freeze_made_by_hand_names_no_slo_however_its_asked_for(
    asked, decided, with_tools, mcp, client, as_role,
):
    """A person's freeze quotes no budget and names no SLO, so a request to override it or to lift it through a tool
    keeps none: the override's ask, the person's approval or rejection and the run name none, and are listed on every
    SLO of the service, as before. An earlier freeze's row, which named one, isn't this freeze's."""
    froze_on, other = await _frozen_on(True, _agent("auto-approve"))
    await storage.lift_deploy_freeze(SERVICE, lifted_by="sam")
    operator = await as_role(Role.OPERATOR)
    resp = await client.post(f"/api/error-budget/services/{SERVICE}/freeze", json={"note": "release train"}, headers=operator)
    assert resp.json()["data"]["already_frozen"] is False, resp.text
    if asked == "override":
        assert (await client.post(f"/api/error-budget/services/{SERVICE}/override", headers=operator)).status_code == 200
    else:
        assert (await mcp.post("/mcp", json=LIFT_TOOL_CALL, headers=operator)).status_code == 200
    [request] = await approval_workflow.list_pending()
    assert request.ask_slo_id is None

    person = await _decide(client, operator, request, "approvals", decided == "approved")

    action = "lift_deployment_freeze" if asked == "override" else "lift_deploy_freeze"
    runs = [row for row in await _rows(action) if row.actor_kind == "agent" and row.status != "pending_approval"]
    assert [row.input_data for row in runs] == ([request.params] if decided == "approved" else [])
    [decision] = [row for row in await _rows(request.action_type) if row.actor_kind == "person"]
    result = f"Deployment freeze overridden for {SERVICE}" if asked == "override" else f"Deploy freeze lifted on {SERVICE}"
    assert _whole(decision) == _decision(request, person, "approvals", decided, result)
    asks = [row for row in await _rows("override_deployment_freeze") if row.status == "pending_approval"]
    assert [_whole(row) for row in asks] == ([_asked_to_override()] if asked == "override" else [])
    for slo in (froze_on, other):
        listed = {row_id for row_id, _ in await _listed_for(client, operator, slo, request.action_type)}
        lifts = {row_id for row_id, _ in await _listed_for(client, operator, slo, action)}
        assert {row.id for row in (decision, *asks)} <= listed
        assert {row.id for row in runs} <= lifts


@pytest.mark.parametrize("asked", ["override", "tool", "its-ask"])
@pytest.mark.parametrize("run_reads", [True, False], ids=["run-reads", "run-unread"])
async def test_a_request_that_kept_no_slo_has_its_run_read_the_one_its_freeze_named(
    asked, run_reads, with_tools, mcp, client, as_role, freeze_row_unread, caplog,
):
    """The read of the freeze's row fails as it's asked, so the request keeps no SLO, as one saved before requests kept
    their ask's, and the ask goes ahead: an override's or the agent's ask's row names none, and the failure is logged.
    Approved, its run reads the SLO the freeze named once it lifts (lifted_freeze_slo), the fallback, and the person's
    approval names what the run read. When that read fails too, the freeze is off all the same, so the run is done, as
    its row and the person's approval say, naming none, listed on every SLO of the service, and that's logged too."""
    operator = await as_role(Role.OPERATOR)
    if asked == "its-ask":
        freeze_row_unread()
        froze_on, other, _, request = await _asks_to_lift(with_tools)
    else:
        froze_on, other = await _frozen_on(True, _agent("auto-approve"))
        freeze_row_unread()
        if asked == "override":
            assert (await client.post(f"/api/error-budget/services/{SERVICE}/override", headers=operator)).status_code == 200
        else:
            assert (await mcp.post("/mcp", json=LIFT_TOOL_CALL, headers=operator)).status_code == 200
        [request] = await approval_workflow.list_pending()
    assert request.ask_slo_id is None
    assert caplog.text.count(f"Failed to read the SLO the freeze on {SERVICE} named: postgres down") == 1
    freeze_row_unread(not run_reads)

    await _decide(client, operator, request, "approvals", True)

    named = {"slo_id": froze_on.id} if run_reads else {}
    action = "lift_deployment_freeze" if asked == "override" else "lift_deploy_freeze"
    asks = [row for row in await _rows(request.action_type) if row.status == "pending_approval"]
    assert [row.input_data for row in asks] == ([] if asked == "tool" else [request.params])
    [run] = [row for row in await _rows(action) if row.status == "executed" and row.actor_kind == "agent"]
    assert await storage.get_active_deploy_freeze(SERVICE) is None
    assert run.input_data == {**request.params, **named}
    [approval] = [row for row in await _rows(request.action_type) if row.status == "approved"]
    assert (approval.input_data, approval.output_data["execution_status"]) == ({**request.params, **named}, "executed")
    for slo in (froze_on, other):
        shown = {row_id for row_id, _ in await _listed_for(client, operator, slo, request.action_type)}
        shown |= {row_id for row_id, _ in await _listed_for(client, operator, slo, action)}
        assert {row.id for row in asks} <= shown
        named_here = slo is froze_on or not run_reads
        assert {run.id, approval.id} & shown == ({run.id, approval.id} if named_here else set())
    logged = caplog.text.count(f"Failed to read the SLO the freeze on {SERVICE} named: postgres down")
    assert logged == (1 if run_reads else 2)


@pytest.mark.parametrize("asked", ["override", "tool"])
async def test_a_request_to_lift_goes_ahead_keeping_no_slo_when_there_is_none_to_read(
    asked, with_tools, mcp, client, as_role, freeze_row_unread, caplog,
):
    """A person's ask to override a freeze, or to lift it through a tool, reads the freeze on the service and the SLO it
    named as it's asked (asked_freeze): the freeze, then its row (freeze_slo). With the freeze read and the read of its
    row failing, it's asked all the same, as it was before it read the SLO: the request is saved keeping the freeze and
    no SLO, the override's row of asking names none, and so does the person's rejection, so they're listed on every
    SLO of the service. The read that fails is logged. (One whose read of the freeze fails asks nobody.)"""
    froze_on, other = await _frozen_on(True, _agent("auto-approve"))
    freeze = await storage.get_active_deploy_freeze(SERVICE)
    freeze_row_unread()
    operator = await as_role(Role.OPERATOR)

    if asked == "override":
        resp = await client.post(f"/api/error-budget/services/{SERVICE}/override", headers=operator)
        assert resp.json()["data"]["approval_status"] == "pending_approval", resp.text
    else:
        resp = await mcp.post("/mcp", json=LIFT_TOOL_CALL, headers=operator)
        assert json.loads(resp.json()["result"]["content"][0]["text"])["executed"] is False, resp.text

    [request] = await approval_workflow.list_pending()
    params = {"service": SERVICE} if asked == "override" else LIFT_TOOL_PARAMS
    assert (request.params, request.ask_slo_id, request.ask_freeze_id) == (params, None, freeze.id)
    assert f"Failed to read the SLO the freeze on {SERVICE} named: postgres down" in caplog.text
    person = await _decide(client, operator, request, "approvals", False)
    rows = await _rows(request.action_type)
    asks = [row for row in rows if row.status == "pending_approval"]
    assert [_whole(row) for row in asks] == ([_asked_to_override()] if asked == "override" else [])
    [decision] = [row for row in rows if row.actor_kind == "person"]
    assert _whole(decision) == _decision(request, person, "approvals", "rejected")
    for slo in (froze_on, other):
        listed = {row_id for row_id, _ in await _listed_for(client, operator, slo, request.action_type)}
        assert listed == {row.id for row in rows}


@pytest.mark.parametrize("asked", ["override", "tool", "its-ask"])
async def test_an_slos_removal_leaves_a_request_that_keeps_it_for_its_ask(asked, with_tools, mcp, client, as_role):
    """A request to lift or override a freeze keeps the SLO its ask named beside its params, not in them: it isn't
    about that SLO, so the SLO's removal leaves it waiting (expire_for_removed_slo reads the params), and its params,
    which its card in Decisions lists, are as they were."""
    operator = await as_role(Role.OPERATOR)
    if asked == "its-ask":
        froze_on, _, _, request = await _asks_to_lift(with_tools)
        params = dict(request.params)
    else:
        froze_on, _ = await _frozen_on(True, _agent("auto-approve"))
        if asked == "override":
            assert (await client.post(f"/api/error-budget/services/{SERVICE}/override", headers=operator)).status_code == 200
            params = {"service": SERVICE}
        else:
            assert (await mcp.post("/mcp", json=LIFT_TOOL_CALL, headers=operator)).status_code == 200
            params = LIFT_TOOL_PARAMS
        [request] = await approval_workflow.list_pending()
    assert (request.ask_slo_id, "slo_id" in request.params) == (froze_on.id, False)

    resp = await client.delete(f"/api/slos/{froze_on.id}", headers=operator)

    assert resp.status_code == 200, resp.text
    kept = await storage.get_approval(request.id)
    assert (kept.status.value, kept.closed_reason, kept.params) == ("pending", None, params)
    assert await storage.get_active_deploy_freeze(SERVICE) is not None


async def test_a_lift_through_a_tool_that_runs_at_once_stands_when_its_freezes_slo_cant_be_read(
    with_tools, mcp, client, as_role, monkeypatch, freeze_row_unread, caplog,
):
    """Under a policy that lets the tool lift at once, a read of the freeze's SLO that fails once it's lifted leaves
    the tool's answer that it lifted and the person's own row done, naming none, on every SLO of the service. The
    failure is logged."""
    from agenttel_server.core.policy import PolicyDecision, policy_engine

    froze_on, other = await _frozen_on(True, _agent("auto-approve"))
    monkeypatch.setitem(policy_engine._overrides, "lift_deploy_freeze", PolicyDecision.AUTO_APPROVE)
    operator = await as_role(Role.OPERATOR)
    freeze_row_unread()

    resp = await mcp.post("/mcp", json=LIFT_TOOL_CALL, headers=operator)

    answer = json.loads(resp.json()["result"]["content"][0]["text"])
    assert answer["executed"] is True, resp.text
    [run] = await _rows("lift_deploy_freeze")
    assert (run.status, run.actor_kind, run.input_data) == ("executed", "person", LIFT_TOOL_PARAMS)
    assert await storage.get_active_deploy_freeze(SERVICE) is None
    for slo in (froze_on, other):
        assert await _listed_for(client, operator, slo, "lift_deploy_freeze") == [(run.id, "Lifted a freeze")]
    assert f"Failed to read the SLO the freeze on {SERVICE} named: postgres down" in caplog.text


async def test_a_lift_of_a_freeze_whose_row_names_no_slo_names_the_one_with_the_least_left_now():
    """The freeze's own row, from before freezes named their SLO: its id and no slo_id. The lift names the SLO
    whose budget the service's is now, as it did then."""
    from agenttel_server.platform.audit import audit_logger

    other, lowest = await _slo(), await _slo()
    await _left(other, 0.6)
    await _left(lowest, 0.4)
    freeze, _ = await storage.start_deploy_freeze(SERVICE, reason="r", started_by="error-budget-agent")
    await audit_logger.log_action(
        agent_id="error-budget-agent", action_type="enforce_deployment_freeze", description="r",
        input_data={"service": SERVICE, "zone": "red", "budget_remaining": 0.05, "burn_rate": 3.1},
        output_data={"service": SERVICE, "freeze_active": True, "freeze_id": freeze.id},
    )

    await _cycle(_agent("auto-approve"))

    [lift] = await _rows("lift_deployment_freeze")
    assert (lift.status, lift.input_data["slo_id"]) == ("executed", lowest.id)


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


async def _burning(slo: SloDefinition, remaining: float, burn: float | None) -> None:
    """``_left``'s budget, burning at ``burn`` over the last hour (None: no requests in it)."""
    await storage.save_slo_budget(SloBudget(
        slo_id=slo.id, budget_remaining=remaining, burn_rate=burn, bad=(1 - remaining) * 100, total=100_000.0,
        allowed_bad=100.0,
    ))


async def _two_burning(tight_first: bool, tight_burn: float | None) -> tuple[SloDefinition, SloDefinition]:
    """``_two``'s SLOs at 5% and 90% left, the one with 90% burning faster: 8× over the last hour."""
    tight, loose = await _two(tight_first, 0.05, 0.9)
    await _burning(tight, 0.05, tight_burn)
    await _burning(loose, 0.9, 8.0)
    return tight, loose


@either_order
@pytest.mark.parametrize(("tight_burn", "words"), [
    (3.1, "burning at 3.1× over the last hour"),
    (None, "with no requests in the last hour"),
], ids=["burning", "no-requests"])
async def test_a_freeze_quotes_the_burn_of_the_slo_whose_budget_it_quotes(tight_first, tight_burn, words):
    """Checkout availability has 5% left at 3.1×, checkout latency 90% at 8×: the freeze quotes availability's
    budget and names it, so the burn beside it is availability's, not latency's faster one."""
    tight, _ = await _two_burning(tight_first, tight_burn)
    agent = _agent("auto-approve")

    for _ in range(2):
        await _cycle(agent)

    [freeze] = await _rows("enforce_deployment_freeze")
    assert (freeze.input_data["slo_id"], freeze.input_data["burn_rate"]) == (tight.id, tight_burn)
    assert freeze.description == f"Its budget is down to 5.0% left, {words}. No deploys until it's back above 15%."


@either_order
async def test_a_freeze_asked_of_a_person_quotes_its_slos_burn_on_its_card_and_once_run(tight_first, registered):
    """The card in Decisions lists the request's burn_rate; approved and run, the freeze's row quotes it."""
    tight, _ = await _two_burning(tight_first, 3.1)

    for _ in range(2):
        await _cycle(registered)
    [request] = await _requests("pending")
    assert request.params["burn_rate"] == 3.1
    await approval_workflow.resolve(request.id, ApprovalDecision(approved=True, decided_by="sam"))

    rows = await _rows("enforce_deployment_freeze")
    assert {row.input_data["burn_rate"] for row in rows} == {3.1}
    [run] = [row for row in rows if row.status == "executed"]
    assert run.description == "Its budget is down to 5.0% left, burning at 3.1× over the last hour. No deploys until it's back above 15%."


@either_order
async def test_a_budget_warning_carries_the_burn_of_the_slo_it_names(tight_first):
    tight, loose = await _two(tight_first, 0.166, 0.9)
    await _burning(tight, 0.166, 1.2)
    await _burning(loose, 0.9, 8.0)
    agent = _agent("auto-approve")

    for _ in range(2):  # warning_sustained_cycles
        await _cycle(agent)

    [row] = await _rows("budget_warning")
    assert (row.input_data["slo_id"], row.input_data["burn_rate"]) == (tight.id, 1.2)


async def test_two_slos_with_the_same_least_left_name_the_one_made_first():
    """A tie keeps one choice from run to run: the SLO the store lists first, the one made first."""
    first, second = await _slo(), await _slo()
    await _burning(first, 0.05, 3.1)
    await _burning(second, 0.05, 8.0)
    agent = _agent("auto-approve")

    for _ in range(2):
        await _cycle(agent)

    [freeze] = await _rows("enforce_deployment_freeze")
    assert (freeze.input_data["slo_id"], freeze.input_data["burn_rate"]) == (first.id, 3.1)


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


async def test_a_deploys_warning_whose_correlation_names_no_slo_names_none():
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
