"""The Error Budget agent on a change in what an SLO counts, from saved budgets.

    a freeze records each SLO's set ──▶ a budget now counts another ──▶ the lift asks a person, once a
    freeze, with why: count only what it serves, or every span again over the store's own lookback
    an approved ask for a freeze that ended meanwhile lifts nothing
    the freeze status says a freeze on a change doesn't lift by itself

The end-to-end cases, through OTLP ingest on every store, are tests/telemetry_store/test_freezes_and_what_slos_count.py.
"""

from __future__ import annotations

import uuid

import pytest

from agenttel_server.agents.error_budget import agent as agent_module
from agenttel_server.agents.error_budget.service_budgets import (
    SetChange,
    active_freezes,
    counted_sets,
    recorded_sets,
    set_change,
)
from agenttel_server.agents.registry import agent_registry
from agenttel_server.data.storage import storage
from agenttel_server.models.approval import ApprovalDecision, ApprovalRequest
from agenttel_server.models.audit import AuditQuery
from agenttel_server.models.slo import SloBudget, SloDefinition, SloType
from agenttel_server.models.telemetry_store import SliSet
from agenttel_server.platform.approval import ApprovalAlreadyResolvedError, approval_workflow
from agenttel_server.platform.gate_scope import in_the_gate
from tests.test_freeze_request_closing import (
    SERVICE,
    _agent,
    _cycle,
    _freeze_request,
    _no_llm,
    _requests,
    _slo,
)

AGENT = "error-budget-agent"


@pytest.fixture
def agent(monkeypatch, memory_telemetry_store):
    """Under require-approval with no LLM, registered so an approval runs through it."""
    monkeypatch.setattr(agent_module, "get_provider_for_scope", _no_llm)
    before = agent_registry.get(AGENT)
    agent = _agent()
    agent_registry.register(agent)
    yield agent
    agent_registry.unregister(AGENT)
    if before is not None:
        agent_registry.register(before)


async def _left(slo: SloDefinition, remaining: float, sli_set: SliSet | None, lookback: int | None = 90) -> None:
    await storage.save_slo_budget(SloBudget(
        slo_id=slo.id, budget_remaining=remaining, burn_rate=0.5, bad=(1 - remaining) * 100, total=100_000.0,
        allowed_bad=100.0, sli_set=sli_set, entry_lookback_days=lookback if sli_set is not None else None,
    ))


async def _asks() -> list:
    return [a for a in await storage.list_approvals() if a.action_type == "lift_deploy_freeze"]


async def _lifted_rows() -> list:
    return (await storage.query_audit_entries(AuditQuery(action_types=("lift_deployment_freeze",)), limit=20)).entries


async def test_its_slos_counting_every_span_again_asks_with_the_stores_own_lookback(agent):
    """Frozen while its SLO counted what it served; now it counts every span, the store having looked
    7 days back (Postgres's raw retention, with RETENTION_RAW_DAYS=7) for a request it served."""
    slo = await _slo()
    await _left(slo, 0.9, SliSet.ALL, lookback=7)
    freeze, _ = await storage.start_deploy_freeze(SERVICE, reason="r", started_by=AGENT, sli_sets={slo.id: "served"})

    await _cycle(agent)

    assert (await storage.get_active_deploy_freeze(SERVICE)).id == freeze.id
    assert await _lifted_rows() == []
    [ask] = await _asks()
    assert (ask.status.value, ask.description, ask.reasoning, ask.risk_level) == (
        "pending", f"Lift the deployment freeze on {SERVICE}?",
        f"Its budget reads 90.0% left, but {SERVICE} hasn't served a request in 7 days, so its SLOs count every "
        "span again, and its successful calls may hide the failures that froze it.",
        "high",
    )
    assert (ask.params["freeze_id"], ask.params["budget_remaining"]) == (freeze.id, 0.9)


async def test_no_lookback_to_say_waits_rather_than_lifts(agent):
    """Counting every span again, on a budget that doesn't say over how long: no lift and no ask yet."""
    slo = await _slo()
    await storage.save_slo_budget(SloBudget(
        slo_id=slo.id, budget_remaining=0.9, burn_rate=0.5, bad=10.0, total=100_000.0, allowed_bad=100.0, sli_set=SliSet.ALL,
    ))
    await storage.start_deploy_freeze(SERVICE, reason="r", started_by=AGENT, sli_sets={slo.id: "served"})

    await _cycle(agent)

    assert await storage.get_active_deploy_freeze(SERVICE) is not None
    assert (await _asks(), await _lifted_rows()) == ([], [])


async def test_a_budget_from_before_the_rule_and_a_freeze_with_no_record_count_the_same(agent):
    """Both measured over every span: the freeze lifts by itself, as it always has."""
    slo = await _slo()
    await _left(slo, 0.9, None)
    await storage.start_deploy_freeze(SERVICE, reason="r", started_by=AGENT)

    await _cycle(agent)

    assert await storage.get_active_deploy_freeze(SERVICE) is None
    assert len(await _lifted_rows()) == 1
    assert await _asks() == []


async def test_an_slo_created_since_the_freeze_changes_nothing_it_counted(agent):
    slo, newer = await _slo(), await _slo()
    await _left(slo, 0.9, SliSet.SERVED)
    await _left(newer, 0.95, SliSet.ALL)
    await storage.start_deploy_freeze(SERVICE, reason="r", started_by=AGENT, sli_sets={slo.id: "served"})

    await _cycle(agent)

    assert await storage.get_active_deploy_freeze(SERVICE) is None
    assert await _asks() == []


async def test_an_approved_ask_lifts_only_the_freeze_it_asked_about(agent):
    """The freeze it asked about was lifted by hand, and a new one started, before the person approved."""
    slo = await _slo()
    await _left(slo, 0.9, SliSet.SERVED)
    await storage.start_deploy_freeze(SERVICE, reason="r", started_by=AGENT)
    await _cycle(agent)
    [ask] = await _asks()
    await storage.lift_deploy_freeze(SERVICE, lifted_by="u-ops")
    newer, _ = await storage.start_deploy_freeze(SERVICE, reason="release train", started_by="u-ops")

    decided = await approval_workflow.resolve(ask.id, ApprovalDecision(approved=True, decided_by="u-lead"))

    assert (decided.execution_status, decided.execution_result) == (
        "failed", f"Nothing lifted: the freeze on {SERVICE} had already ended.",
    )
    assert (await storage.get_active_deploy_freeze(SERVICE)).id == newer.id


async def _asked_at_90(agent) -> tuple[SloDefinition, str, ApprovalRequest]:
    slo = await _slo()
    await _left(slo, 0.9, SliSet.SERVED)
    freeze, _ = await storage.start_deploy_freeze(SERVICE, reason="r", started_by=AGENT, sli_sets={slo.id: "all"})
    await _cycle(agent)
    [ask] = await _asks()
    return slo, freeze.id, ask


async def _decision_and_lift_rows() -> tuple[object, list]:
    rows = (await storage.query_audit_entries(AuditQuery(action_types=("lift_deploy_freeze",)), limit=20)).entries
    [decision] = [r for r in rows if r.status == "approved"]
    return decision, [r for r in rows if r.status in ("executed", "failed")]


async def test_an_approved_ask_says_who_approved_it_in_the_lifts_row(agent):
    """The lift's own row, in the audit log and Activity, names the person who approved it, as the
    decision's row records; that row reads Done, the lift's saying what came of it. The notification
    gives the budget it lifted on."""
    slo, freeze_id, ask = await _asked_at_90(agent)
    await _left(slo, 0.8, SliSet.SERVED)

    decided = await approval_workflow.resolve(ask.id, ApprovalDecision(approved=True, decided_by="u-lead"))

    assert (decided.execution_status, decided.execution_result) == ("executed", f"Deployment freeze lifted on {SERVICE}")
    assert await storage.get_active_deploy_freeze(SERVICE) is None
    decision, [lifted] = await _decision_and_lift_rows()
    assert (decision.approved_by, decision.outcome, decision.outcome_detail) == ("u-lead", "executed", None)
    assert (lifted.status, lifted.description) == ("executed", f"Lifted the deployment freeze on {SERVICE}: approved by u-lead.")
    assert (lifted.service, lifted.approved_by) == (SERVICE, "u-lead")  # what Activity words it from
    assert (lifted.input_data["freeze_id"], lifted.input_data["budget_remaining"]) == (freeze_id, 0.8)


@pytest.mark.parametrize("remaining", [0.12, 0.15, 0.0])
async def test_an_approved_ask_lifts_nothing_once_the_budget_is_back_under_the_lift_line(agent, remaining):
    """Asked at 90% left. Read again when the person approves: at or under the lift line, 15%, nothing
    lifts, whether it waits there (12%), sits on the line, or went red in the cycle before the agent
    closed the ask (0%)."""
    slo, freeze_id, ask = await _asked_at_90(agent)
    await _left(slo, remaining, SliSet.SERVED)

    decided = await approval_workflow.resolve(ask.id, ApprovalDecision(approved=True, decided_by="u-lead"))

    assert (decided.execution_status, decided.execution_result) == (
        "failed", f"Nothing lifted: {SERVICE}'s budget fell back to 15% or less.",
    )
    assert (await storage.get_active_deploy_freeze(SERVICE)).id == freeze_id
    _, [refused] = await _decision_and_lift_rows()
    assert (refused.status, refused.outcome_detail) == ("failed", f"Nothing lifted: {SERVICE}'s budget fell back to 15% or less.")
    # The freeze it asked about is still on: its row says why alone, never freeze_active false as one whose freeze ended
    assert refused.output_data == {"result": f"Nothing lifted: {SERVICE}'s budget fell back to 15% or less."}


async def test_the_lift_line_an_approved_ask_reads_is_the_agents_own(agent):
    """The line is the agent's lift threshold, not a figure of its own: at 20%, 18% left lifts nothing."""
    agent.config.params["freeze_lift_threshold"] = 0.2
    slo, _, ask = await _asked_at_90(agent)
    await _left(slo, 0.18, SliSet.SERVED)

    decided = await approval_workflow.resolve(ask.id, ApprovalDecision(approved=True, decided_by="u-lead"))

    assert decided.execution_result == f"Nothing lifted: {SERVICE}'s budget fell back to 20% or less."


@pytest.mark.parametrize("remaining", [0.12, 0.15, 0.0])
async def test_an_approval_refused_under_the_lift_line_asks_again_once_the_budget_recovers(agent, remaining):
    """An approved ask that lifted nothing doesn't stand for the freeze, as a closed one doesn't: while the
    budget is low the agent asks nothing, and the freeze status says it asks before lifting; once the
    budget is back over the lift line it asks again, with the new figure, once."""
    slo, freeze_id, ask = await _asked_at_90(agent)
    await _left(slo, remaining, SliSet.SERVED)
    decided = await approval_workflow.resolve(ask.id, ApprovalDecision(approved=True, decided_by="u-lead"))
    assert (decided.status.value, decided.execution_status) == ("approved", "failed")

    for _ in range(2):
        await _cycle(agent)
    assert [a.id for a in await _asks()] == [ask.id]
    [listed] = await active_freezes()
    assert (listed["lifts_by_itself"], listed["asks_before_lifting"]) == (False, True)

    await _left(slo, 0.8, SliSet.SERVED)
    await _cycle(agent)

    assert (await storage.get_active_deploy_freeze(SERVICE)).id == freeze_id
    assert await _lifted_rows() == []
    [again] = [a for a in await _asks() if a.status.value == "pending"]
    assert (again.params["freeze_id"], again.reasoning.split(",")[0]) == (freeze_id, "Its budget reads 80.0% left")
    await _cycle(agent)
    assert len(await _asks()) == 2


@pytest.mark.parametrize("remaining,lifted", [(0.2, False), (0.3, False), (0.35, True)])
async def test_an_approved_ask_lifts_nothing_on_a_budget_red_by_the_services_own_line(agent, remaining, lifted):
    """The service's own red line, 30%, is over the lift line, 15%: read again on approval, a budget at or
    under it is red, where the agent doesn't lift, and nothing lifts. Over it, the ask's freeze lifts."""
    await agent.memory.set(f"zone_thresholds_{SERVICE}", {"green": 0.6, "yellow": 0.45, "orange": 0.3})
    slo, freeze_id, ask = await _asked_at_90(agent)
    await _left(slo, remaining, SliSet.SERVED)

    decided = await approval_workflow.resolve(ask.id, ApprovalDecision(approved=True, decided_by="u-lead"))

    if lifted:
        assert decided.execution_status == "executed"
        assert await storage.get_active_deploy_freeze(SERVICE) is None
    else:
        assert (decided.execution_status, decided.execution_result) == (
            "failed", f"Nothing lifted: {SERVICE}'s budget fell back to 30% or less.",
        )
        assert (await storage.get_active_deploy_freeze(SERVICE)).id == freeze_id


async def test_the_freeze_status_says_the_agent_asks_only_while_it_would(agent):
    """Waiting in Decisions, it asks before lifting. Rejected, it won't ask again while that freeze holds,
    so only a person lifts it: the page says that, not that the agent asks."""
    slo, _, ask = await _asked_at_90(agent)
    [listed] = await active_freezes()
    assert (listed["lifts_by_itself"], listed["asks_before_lifting"]) == (False, True)

    await approval_workflow.resolve(ask.id, ApprovalDecision(approved=False, decided_by="u-lead"))
    for _ in range(2):
        await _cycle(agent)

    assert [a.id for a in await _asks()] == [ask.id]
    [listed] = await active_freezes()
    assert (listed["lifts_by_itself"], listed["asks_before_lifting"]) == (False, False)


async def test_the_freeze_status_says_one_on_a_change_doesnt_lift_by_itself(agent):
    slo = await _slo()
    await _left(slo, 0.9, SliSet.SERVED)
    await storage.start_deploy_freeze(SERVICE, reason="r", started_by=AGENT, sli_sets={slo.id: "all"})
    [listed] = await active_freezes()
    assert (listed["lifts_by_itself"], listed["asks_before_lifting"]) == (False, True)

    await _left(slo, 0.9, SliSet.ALL)
    [listed] = await active_freezes()
    assert (listed["lifts_by_itself"], listed["asks_before_lifting"]) == (True, False)


async def test_a_freeze_the_agent_cant_lift_doesnt_say_it_asks(agent):
    """Started by a person: only a person lifts it, whatever its SLOs count, so the agent asks nothing."""
    slo = await _slo()
    await _left(slo, 0.9, SliSet.SERVED)
    await storage.start_deploy_freeze(SERVICE, reason="release train", started_by="u-ops", sli_sets={slo.id: "all"})

    [listed] = await active_freezes()

    assert (listed["lifts_by_itself"], listed["asks_before_lifting"]) == (False, False)


async def test_a_waiting_request_asked_on_what_its_slo_counted_then_stays_on_a_change(agent):
    """A request records its SLOs' sets; recovered on another set, it waits for the person."""
    slo = await _slo()
    await _left(slo, 0.9, SliSet.SERVED)
    request = await _freeze_request(sli_sets={slo.id: "all"})

    await _cycle(agent)

    assert (await storage.get_approval(request)).status.value == "pending"


def test_a_change_either_way():
    counted = {
        "a": {"set": "served", "lookback_days": 90, "operation": "POST /pay", "set_matters": True},
        "b": {"set": "all", "lookback_days": 90, "operation": None, "set_matters": True},
    }
    assert set_change({"a": "served", "b": "all"}, counted) is None
    assert set_change(None, counted) == SetChange(to_served=("POST /pay",))  # no record: every span
    assert set_change({"a": "served", "b": "served"}, counted) == set_change({"b": "served"}, counted)
    assert set_change({"b": "served"}, counted) == SetChange(to_all=(None,), lookback_days=90)
    assert set_change({"c": "served"}, counted) is None  # an SLO it named is gone; the others weren't named


def test_an_slo_that_stopped_serving_is_a_change_whatever_set_it_counts():
    counted = {
        "pay": {"set": "served", "lookback_days": 90, "operation": "POST /pay", "set_matters": True, "stopped_serving": True},
        "status": {"set": "served", "lookback_days": 90, "operation": "GET /status", "set_matters": True, "stopped_serving": False},
    }
    assert set_change({"pay": "served", "status": "served"}, counted) == SetChange(stopped=("POST /pay",))
    assert set_change({"pay": "all"}, counted) == SetChange(stopped=("POST /pay",))
    assert set_change(None, counted) == SetChange(stopped=("POST /pay",), to_served=("GET /status",))
    assert set_change({"status": "served"}, counted) is None  # it set no zone when it froze


def test_a_set_that_decides_nothing_an_slo_reads_now_changes_nothing():
    """POST /legacy has no spans in its window at all: it reads no data whichever set it counts, so its
    set can't be what made the service read recovered. POST /pay reads none only because it counts what
    it serves, and its calls out in the window aren't that: its set took it off the zone."""
    counted = {
        "legacy": {"set": "all", "lookback_days": 90, "operation": "POST /legacy", "set_matters": False},
        "pay": {"set": "served", "lookback_days": 90, "operation": "POST /pay", "set_matters": True, "stopped_serving": True},
    }
    assert set_change({"legacy": "served"}, counted) is None
    assert set_change({"legacy": "served", "pay": "all"}, counted) == SetChange(stopped=("POST /pay",))


def _budget(slo: SloDefinition, **fields) -> SloBudget:
    return SloBudget(**{
        "slo_id": slo.id, "budget_remaining": 0.0, "burn_rate": 2.0, "bad": 13.0, "total": 100.0, "allowed_bad": 5.0,
        "sli_set": SliSet.ALL, "entry_lookback_days": 90, **fields,
    })


async def test_a_freeze_records_only_the_slos_that_set_the_zone():
    """What it records is what could have held it: an SLO with no data, still warming up, or low on too
    few bad requests sets no zone, and one that starts counting later only adds a budget to the least."""
    red, quiet, warming, few = [await _op_slo(op) for op in ("POST /pay", "GET /v2/items", "GET /new", "GET /rare")]
    budgets = {
        red.id: _budget(red),
        quiet.id: _budget(quiet, has_data=False, budget_remaining=1.0, bad=None, total=None, status_reason="no_requests"),
        warming.id: _budget(warming, warming_up=True),
        few.id: _budget(few, bad=2.0, low_traffic=True),
    }

    counted = counted_sets([red, quiet, warming, few], budgets)

    assert recorded_sets(counted[SERVICE]) == {red.id: "all"}
    assert {slo_id: entry["operation"] for slo_id, entry in counted[SERVICE].items()} == {
        red.id: "POST /pay", quiet.id: "GET /v2/items", warming.id: "GET /new", few.id: "GET /rare",
    }


async def _op_slo(operation: str | None) -> SloDefinition:
    slo = SloDefinition(
        id=str(uuid.uuid4()), name=f"{operation} availability", service_name=SERVICE, operation_name=operation,
        slo_type=SloType.AVAILABILITY, target=0.999,
    )
    await storage.save_slo(slo)
    return slo


async def test_an_slo_its_set_took_off_the_zone_still_asks(agent):
    """Frozen while POST /pay counted every span, red on failed calls out under its name; one SERVER span
    since, before its window, and it counts what it serves, none of it in the window: No data,
    stopped_serving, out of the zone. The service reads healthy on GET /status alone, and counted over
    every span POST /pay's calls would still hold it red."""
    pay, status = await _op_slo("POST /pay"), await _op_slo("GET /status")
    await storage.save_slo_budget(SloBudget(
        slo_id=pay.id, budget_remaining=1.0, has_data=False, status="no_data", status_reason="stopped_serving",
        sli_set=SliSet.SERVED, entry_lookback_days=90,
    ))
    await _left(status, 0.9, SliSet.SERVED)
    freeze, _ = await storage.start_deploy_freeze(SERVICE, reason="r", started_by=AGENT, sli_sets={pay.id: "all", status.id: "served"})

    await _cycle(agent)

    assert (await storage.get_active_deploy_freeze(SERVICE)).id == freeze.id
    [ask] = await _asks()
    assert ask.reasoning == (
        "Its budget reads 90.0% left, but POST /pay served no requests in its SLO's window, so the failures that "
        f"froze {SERVICE} aren't counted any more."
    )


async def _stopped(slo: SloDefinition) -> None:
    """Its operation served nothing in its window while its calls out went on: No data, stopped_serving."""
    await storage.save_slo_budget(SloBudget(
        slo_id=slo.id, budget_remaining=1.0, has_data=False, status="no_data", status_reason="stopped_serving",
        sli_set=SliSet.SERVED, entry_lookback_days=90,
    ))


@pytest.mark.parametrize("operation,said", [
    ("POST /pay", f"POST /pay served no requests in its SLO's window, so the failures that froze {SERVICE} aren't "
                  "counted any more."),
    (None, f"{SERVICE} served no requests in its SLO's window, so the failures that froze it aren't counted any more."),
])
async def test_an_slo_that_set_the_zone_and_stopped_serving_asks_whatever_it_counts(agent, operation, said):
    """Frozen while POST /pay served, red; it stopped serving and its calls out go on. It counts what it
    serves, as recorded, so nothing changed set: it reads no data and leaves the zone, and the service
    reads 90% on GET /status alone, where a count over every span would still take in its failed calls.
    An SLO on the whole service names the service once and ends "froze it"."""
    pay, status = await _op_slo(operation), await _op_slo("GET /status")
    await _stopped(pay)
    await _left(status, 0.9, SliSet.SERVED)
    freeze, _ = await storage.start_deploy_freeze(
        SERVICE, reason="r", started_by=AGENT, sli_sets={pay.id: "served", status.id: "served"},
    )

    await _cycle(agent)

    assert (await storage.get_active_deploy_freeze(SERVICE)).id == freeze.id
    assert await _lifted_rows() == []
    [ask] = await _asks()
    assert (ask.description, ask.reasoning) == (
        f"Lift the deployment freeze on {SERVICE}?", f"Its budget reads 90.0% left, but {said}",
    )
    [listed] = await active_freezes()
    assert listed["lifts_by_itself"] is False


@pytest.mark.parametrize("names,named", [
    (["POST /b", "POST /a"], "POST /a and POST /b"),
    (["POST /c", "POST /a", "POST /b"], "POST /a, POST /b and POST /c"),
    (["POST /e", "POST /d", "POST /c", "POST /b", "POST /a"], "POST /a, POST /b, POST /c and 2 more"),
])
async def test_the_words_for_several_operations_that_stopped_serving(agent, names, named):
    """Several SLOs that set the zone stopped serving: their SLOs' windows, three named at most, as the
    words for every span name them."""
    stopped = [await _op_slo(name) for name in names]
    for slo in stopped:
        await _stopped(slo)
    status = await _op_slo("GET /status")
    await _left(status, 0.9, SliSet.SERVED)
    await storage.start_deploy_freeze(
        SERVICE, reason="r", started_by=AGENT, sli_sets={slo.id: "served" for slo in [*stopped, status]},
    )

    await _cycle(agent)

    [ask] = await _asks()
    assert ask.reasoning == (
        f"Its budget reads 90.0% left, but {named} served no requests in their SLOs' windows, so the failures "
        f"that froze {SERVICE} aren't counted any more."
    )


async def test_an_slo_that_stopped_serving_and_set_no_zone_then_changes_nothing(agent):
    """Not recorded: it set no zone when the freeze was measured, so it can't have held it."""
    pay, status = await _op_slo("POST /pay"), await _op_slo("GET /status")
    await _stopped(pay)
    await _left(status, 0.9, SliSet.SERVED)
    await storage.start_deploy_freeze(SERVICE, reason="r", started_by=AGENT, sli_sets={status.id: "served"})

    await _cycle(agent)

    assert await storage.get_active_deploy_freeze(SERVICE) is None
    assert await _asks() == []


async def test_a_waiting_request_stays_when_an_slo_it_recorded_stopped_serving(agent):
    pay, status = await _op_slo("POST /pay"), await _op_slo("GET /status")
    await _stopped(pay)
    await _left(status, 0.9, SliSet.SERVED)
    request = await _freeze_request(sli_sets={pay.id: "served", status.id: "served"})

    await _cycle(agent)

    assert (await storage.get_approval(request)).status.value == "pending"


async def test_an_slo_reading_no_data_on_either_set_lifts_by_itself(agent):
    """POST /legacy served when it froze and has no spans in its window now: it reads no data whatever
    it counts, so the change to every span is nothing the lift rests on."""
    pay, legacy = await _op_slo("POST /pay"), await _op_slo("POST /legacy")
    await _left(pay, 0.9, SliSet.SERVED)
    await storage.save_slo_budget(SloBudget(
        slo_id=legacy.id, budget_remaining=1.0, has_data=False, status="no_data", status_reason="no_requests",
        sli_set=SliSet.ALL, entry_lookback_days=90,
    ))
    await storage.start_deploy_freeze(SERVICE, reason="r", started_by=AGENT, sli_sets={pay.id: "served", legacy.id: "served"})

    await _cycle(agent)

    assert await storage.get_active_deploy_freeze(SERVICE) is None
    assert (len(await _lifted_rows()), await _asks()) == (1, [])


async def test_the_words_name_the_operation_counting_every_span_again(agent):
    """POST /legacy served when it froze, and its last request left the lookback; POST /pay serves on."""
    pay, legacy = await _op_slo("POST /pay"), await _op_slo("POST /legacy")
    await _left(pay, 0.95, SliSet.SERVED)
    await _left(legacy, 0.9, SliSet.ALL, lookback=90)
    await storage.start_deploy_freeze(SERVICE, reason="r", started_by=AGENT, sli_sets={pay.id: "served", legacy.id: "served"})

    await _cycle(agent)

    [ask] = await _asks()
    assert ask.reasoning == (
        "Its budget reads 90.0% left, but POST /legacy hasn't served a request in 90 days, so its SLOs count every "
        f"span again, and its successful calls may hide the failures that froze {SERVICE}."
    )


async def test_the_words_for_several_operations_counting_every_span_again(agent):
    first, second = await _op_slo("POST /b"), await _op_slo("POST /a")
    await _left(first, 0.95, SliSet.ALL, lookback=7)
    await _left(second, 0.9, SliSet.ALL, lookback=7)
    await storage.start_deploy_freeze(SERVICE, reason="r", started_by=AGENT, sli_sets={first.id: "served", second.id: "served"})

    await _cycle(agent)

    [ask] = await _asks()
    assert ask.reasoning == (
        "Its budget reads 90.0% left, but POST /a and POST /b haven't served a request in 7 days, so their SLOs "
        f"count every span again, and their successful calls may hide the failures that froze {SERVICE}."
    )


@pytest.mark.parametrize("names,named", [
    (["POST /c", "POST /a", "POST /b"], "POST /a, POST /b and POST /c"),
    (["POST /e", "POST /d", "POST /c", "POST /b", "POST /a"], "POST /a, POST /b, POST /c and 2 more"),
])
async def test_the_words_name_up_to_three_operations(agent, names, named):
    """Three by name; four or more name the first three and count the rest."""
    for name in names:
        await _left(await _op_slo(name), 0.9, SliSet.ALL, lookback=90)
    await storage.start_deploy_freeze(
        SERVICE, reason="r", started_by=AGENT, sli_sets={slo.id: "served" for slo in await storage.list_slos()},
    )

    await _cycle(agent)

    [ask] = await _asks()
    assert ask.reasoning == (
        f"Its budget reads 90.0% left, but {named} haven't served a request in 90 days, so their SLOs count every "
        f"span again, and their successful calls may hide the failures that froze {SERVICE}."
    )


@pytest.mark.parametrize("operation,said", [
    (None, f"{SERVICE} hasn't served a request in 1 day, so its SLOs count every span again, and its successful calls "
           "may hide the failures that froze it."),
    ("POST /legacy", "POST /legacy hasn't served a request in 1 day, so its SLOs count every span again, and its "
                     f"successful calls may hide the failures that froze {SERVICE}."),
])
async def test_a_lookback_of_one_day_says_1_day(agent, operation, said):
    """A store that keeps a day: "in 1 day", for the whole service and for an operation."""
    slo = await _op_slo(operation)
    await _left(slo, 0.9, SliSet.ALL, lookback=1)
    await storage.start_deploy_freeze(SERVICE, reason="r", started_by=AGENT, sli_sets={slo.id: "served"})

    await _cycle(agent)

    [ask] = await _asks()
    assert ask.reasoning == f"Its budget reads 90.0% left, but {said}"


async def test_the_words_name_what_counts_only_what_it_serves_when_another_slo_doesnt(agent):
    """A worker's service-wide SLO now counts what it serves, after a probe; its SLO on the job still
    counts every span, so "its SLOs count only the requests it serves" wouldn't be true."""
    whole, job = await _op_slo(None), await _op_slo("job")
    await _left(whole, 0.9, SliSet.SERVED)
    await _left(job, 0.95, SliSet.ALL)
    await storage.start_deploy_freeze(SERVICE, reason="r", started_by=AGENT, sli_sets={whole.id: "all", job.id: "all"})

    await _cycle(agent)

    [ask] = await _asks()
    assert ask.reasoning == (
        "Its budget reads 90.0% left, but since the freeze its SLOs for the whole service count only the requests "
        f"it serves, so the 90.0% may leave out the failures that froze {SERVICE}."
    )


def _tool_request(**params) -> ApprovalRequest:
    """A lift asked for through the chat or MCP tool: the agent's id and action type, no freeze."""
    return ApprovalRequest(
        id=str(uuid.uuid4()), agent_id=AGENT, action_id=str(uuid.uuid4()), action_type="lift_deploy_freeze",
        description=f"Lift deploy freeze on {SERVICE}: please", reasoning="pat asked for this",
        params={"service": SERVICE, "reason": "please", **params}, risk_level="medium",
    )


@pytest.mark.parametrize("answer", ["rejected", "pending"])
async def test_a_lift_asked_for_through_a_tool_doesnt_make_it_ask_again(agent, answer):
    """Asked once a freeze, whatever the newest lift request on the service: a person's, through the
    tool, after the agent's."""
    slo = await _slo()
    await _left(slo, 0.9, SliSet.SERVED)
    await storage.start_deploy_freeze(SERVICE, reason="r", started_by=AGENT, sli_sets={slo.id: "all"})
    await _cycle(agent)
    [ask] = await _asks()
    if answer == "rejected":
        await approval_workflow.resolve(ask.id, ApprovalDecision(approved=False, decided_by="u-lead"))
    tool = _tool_request()
    await storage.save_approval(tool)

    for _ in range(3):
        await _cycle(agent)

    assert sorted((a.id, a.status.value) for a in await _asks()) == sorted([(ask.id, answer), (tool.id, "pending")])


async def test_a_waiting_ask_closes_once_the_budget_is_red_again(agent):
    """Asked at 90% left; the budget then reads 0%. The ask's figure no longer holds and approving it would
    lift a freeze on a spent budget, so it closes, as a freeze request does once its budget recovers. Under
    the lift line but over the red one it waits, so a budget hovering at the line isn't asked about again
    and again. Recovered again, it's asked anew, with the new figure."""
    slo = await _slo()
    await _left(slo, 0.9, SliSet.SERVED)
    freeze, _ = await storage.start_deploy_freeze(SERVICE, reason="r", started_by=AGENT, sli_sets={slo.id: "all"})
    await _cycle(agent)
    [ask] = await _asks()

    await _left(slo, 0.12, SliSet.SERVED)
    await _cycle(agent)
    assert (await storage.get_approval(ask.id)).status.value == "pending"

    await _left(slo, 0.0, SliSet.SERVED)
    await _cycle(agent)

    closed = await storage.get_approval(ask.id)
    assert (closed.status.value, closed.closed_reason) == ("expired", "budget fell to 10% or less")
    with pytest.raises(ApprovalAlreadyResolvedError):
        await approval_workflow.resolve(ask.id, ApprovalDecision(approved=True, decided_by="u-lead"))
    assert (await storage.get_active_deploy_freeze(SERVICE)).id == freeze.id
    [row] = (await storage.query_audit_entries(AuditQuery(action_types=("close_lift_request",)), limit=20)).entries
    assert (row.status, row.description) == (
        "executed", f"Closed the request to lift the freeze on {SERVICE}: budget fell to 10% or less",
    )
    for _ in range(2):
        await _cycle(agent)
    assert [a.id for a in await _asks()] == [ask.id]  # red: no new ask, and the freeze holds
    assert [r.status.value for r in await _requests()] == []

    await _left(slo, 0.8, SliSet.SERVED)
    await _cycle(agent)
    [again] = [a for a in await _asks() if a.status.value == "pending"]
    assert (again.params["freeze_id"], again.reasoning.split(",")[0]) == (freeze.id, "Its budget reads 80.0% left")


async def test_the_red_line_a_closed_ask_names_is_the_services_own(agent):
    """A service's own zone thresholds move its red line, and the reason says that line."""
    await agent.memory.set(f"zone_thresholds_{SERVICE}", {"orange": 0.2})
    slo, _, ask = await _asked_at_90(agent)
    await _left(slo, 0.19, SliSet.SERVED)

    await _cycle(agent)

    assert (await storage.get_approval(ask.id)).closed_reason == "budget fell to 20% or less"


@pytest.mark.parametrize("how", ["lifted by a person", "replaced"])
async def test_a_waiting_ask_closes_once_its_freeze_ended(agent, how):
    """Lifted by a person, or replaced by a new freeze, while the ask waits: there's nothing left to
    approve. Only that ask closes: one about the new freeze stays."""
    slo, freeze_id, ask = await _asked_at_90(agent)
    await storage.lift_deploy_freeze(SERVICE, lifted_by="u-ops")
    if how == "replaced":
        await storage.start_deploy_freeze(SERVICE, reason="r", started_by=AGENT, sli_sets={slo.id: "all"})

    await _cycle(agent)

    closed = await storage.get_approval(ask.id)
    assert (closed.status.value, closed.closed_reason) == ("expired", "freeze already ended")
    [row] = (await storage.query_audit_entries(AuditQuery(action_types=("close_lift_request",)), limit=20)).entries
    assert row.description == f"Closed the request to lift the freeze on {SERVICE}: freeze already ended"
    waiting = [a for a in await _asks() if a.status.value == "pending"]
    if how == "replaced":
        [newer] = waiting
        assert newer.params["freeze_id"] != freeze_id
        await _cycle(agent)
        assert (await storage.get_approval(newer.id)).status.value == "pending"
    else:
        assert waiting == []


async def test_a_waiting_ask_closes_once_the_agent_lifted_its_freeze_by_itself(agent):
    """What its SLO counts went back to what was recorded: the agent lifts the freeze by itself, and the
    ask, about a freeze that ended, closes on the next cycle."""
    slo, _, ask = await _asked_at_90(agent)
    await _left(slo, 0.9, SliSet.ALL)

    await _cycle(agent)
    assert await storage.get_active_deploy_freeze(SERVICE) is None
    await _cycle(agent)

    closed = await storage.get_approval(ask.id)
    assert (closed.status.value, closed.closed_reason) == ("expired", "freeze already ended")


@pytest.mark.parametrize("found,result", [(True, "Closed 1 request to lift the freeze"), (False, "Closed 0 requests to lift freezes")])
async def test_closing_an_ask_says_how_many_it_closed(agent, found, result):
    _, _, ask = await _asked_at_90(agent)
    action = agent_module.AgentAction(
        id=str(uuid.uuid4()), agent_id=AGENT, action_type="close_lift_request", tenant_id=agent_module.get_tenant_id(),
        description=f"Close the request to lift the freeze on {SERVICE}: freeze already ended",
        params={"service": SERVICE, "approval_id": ask.id if found else "no-such-request", "closed_reason": "freeze already ended"},
    )

    with in_the_gate(agent.id):  # as an approved request's run is
        done = await agent.execute(action)

    assert (done.status, done.result) == ("executed", result)


async def test_a_lift_a_person_asked_for_stays_when_the_budget_is_red_again(agent):
    """One asked for through the tool rests on the person's reason, not on a budget: it stays."""
    slo = await _slo()
    await _left(slo, 0.0, SliSet.SERVED)
    await storage.start_deploy_freeze(SERVICE, reason="r", started_by=AGENT, sli_sets={slo.id: "served"})
    tool = _tool_request()
    await storage.save_approval(tool)

    await _cycle(agent)

    assert (await storage.get_approval(tool.id)).status.value == "pending"
