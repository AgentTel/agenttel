"""The Error Budget agent's rows that quote a budget name the SLO whose budget it is, and a lift its freeze's.

    a service's budget ──▶ its tightest SLO's (summarize) ──▶ a warning and a freeze quote it
        └─▶ their params carry that SLO's slo_id, and so does every row of theirs: an SLO's drill-down
            reads input_data.slo_id and leaves out a row that names another SLO
        └─▶ the burn a freeze quotes, and a warning carries, is that SLO's, not another's that burns faster;
            two SLOs with the same least left: the one made first
    a lift by itself ──▶ quotes it too, but names the SLO its freeze named (freeze_slo), whichever has the
                         least left by then: asked, approved, run or only recorded. A freeze that named
                         none: the tightest now
    a lift by hand ──▶ names the SLO its freeze named too (freeze_slo), so it's listed on that SLO's
                       drill-down alone. A freeze made by hand, or one that named none: none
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
from agenttel_server.auth.models import Role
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
    assert lift.description == "Its budget is back to 40.0% left. Deploys can go ahead."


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


async def _listed_for(client, operator: dict[str, str], slo: SloDefinition) -> list[tuple[str, str]]:
    """The lifts an SLO's drill-down reads (GET /api/audit slo=), those that name it or none, by id and label."""
    resp = await client.get(f"/api/audit?service={SERVICE}&slo={slo.id}&action=lift_deployment_freeze", headers=operator)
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
    every other read works."""
    from agenttel_server.agents.error_budget.service_budgets import FREEZE_ACTION_TYPES

    real = storage.query_audit_entries

    async def down(query: AuditQuery, *args, **kwargs):
        if query.action_types == FREEZE_ACTION_TYPES:
            raise ConnectionError("postgres down")
        return await real(query, *args, **kwargs)

    return lambda: monkeypatch.setattr(storage, "query_audit_entries", down)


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
