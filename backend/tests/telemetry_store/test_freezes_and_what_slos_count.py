"""A freeze lifted, or a freeze request closed, on a change in what an SLO counts goes to a person.

End to end on plain OTel spans through OTLP ingest and both agents, on every store.

    red, frozen (or asking), each SLO's set recorded ─▶ the set changes ─▶ budget reads healthy
        └─▶ no lift by itself: a lift_deploy_freeze request, with why ─▶ approved: lifted
                                                                     └─▶ rejected: held, not asked again
        └─▶ a waiting freeze request stays waiting
    the set unchanged ─▶ lift by itself, close a waiting request, as before

Only a SERVER, CONSUMER or unknown-kind span decides that a key has entry spans. One health probe on
a worker that serves nothing turns its service-wide SLO from every span to the probe and its INTERNAL
roots for the whole lookback: it read 51 requests and none bad, and the Error Budget agent lifted its
freeze while its steps and calls kept failing. Figures at 95%: left = 1 - bad / (requests x 0.05).

The traffic here starts 30 hours or 2 days back, so each budget covers that much of its 30-day window, and
the words asking a person say so after the figure: "100.0% left (measured over 1.3 of 30 days)".
"""

from __future__ import annotations

import uuid

import pytest
from httpx import AsyncClient
from opentelemetry.trace import SpanKind

from agenttel_server.agents.error_budget.tools import DeployFreezeInput, _tool_lift_deploy_freeze
from agenttel_server.data.storage import storage
from agenttel_server.models.approval import ApprovalRequest
from agenttel_server.models.capabilities import ToolCallContext
from agenttel_server.models.slo import SloDefinition, SloType
from agenttel_server.models.telemetry_store import SliSet
from agenttel_server.platform.telemetry.derive import derive_pass
from agenttel_server.platform.telemetry_store import telemetry_store
from agenttel_server.platform.telemetry_store.memory import MemoryTelemetryStore
from agenttel_server.platform.telemetry_store.postgres import PostgresTelemetryStore
from tests.integration.test_plain_otel_error_budget_e2e import (  # noqa: F401 - its fixtures, read below
    AGENT,
    SERVICE,
    _ago,
    _clean_streaming_state,
    _past_warm_up,
    _rows,
    _send,
    budget_agent,
    cycle,
)
from tests.sli_traffic import save_slo
from tests.test_freeze_request_closing import _requests

TITLE = f"Lift the deployment freeze on {SERVICE}?"


@pytest.fixture(params=["memory", "postgres", "clickhouse"])
def on(request):
    """Each store behind the proxy ingest, the derive pass and both agents go through, for this test."""
    if request.param == "memory":
        store = MemoryTelemetryStore()
    elif request.param == "postgres":
        store = PostgresTelemetryStore(request.getfixturevalue("_pg_storage"), build_index=False)
    else:
        store = request.getfixturevalue("clickhouse_store")
    previous = telemetry_store.backend
    telemetry_store.set_backend(store)
    yield store
    telemetry_store.set_backend(previous)


@pytest.fixture
def run(request):
    """One worker pass between batches of spans: derive, then the SLO agent's cycle and the Error Budget
    agent's, with no LLM, the Error Budget agent registered so an approval runs through it."""
    return request.getfixturevalue("cycle")


async def _lift_requests(status: str | None = None) -> list[ApprovalRequest]:
    found = await storage.list_approvals(status=status) if status else await storage.list_approvals()
    return [a for a in found if a.action_type == "lift_deploy_freeze"]


async def _worker(client: AsyncClient, at) -> None:
    """A worker that serves nothing: 50 INTERNAL roots 'job', 30 INTERNAL steps in them (3 failed) and
    20 CLIENT calls in them (10 failed). Its service-wide SLO counts every span: 100, 13 bad."""
    await _send(client, at, good=50, kind=SpanKind.INTERNAL, operation="job")
    await _send(client, at, good=27, errors=3, kind=SpanKind.INTERNAL, operation="step", in_a_request=True)
    await _send(client, at, good=10, errors=10, kind=SpanKind.CLIENT, operation="call", in_a_request=True)


async def _red_worker(client: AsyncClient, run) -> tuple[SloDefinition, ApprovalRequest]:
    """100 spans, 13 bad, 5 allowed: 0% left, and a freeze request recording that it counted every span."""
    await _past_warm_up()
    await _worker(client, _ago(hours=30))
    slo = await save_slo(SloType.AVAILABILITY, 0.95, SERVICE, None)
    for _ in range(3):
        await run()
    left = await storage.get_slo_budget(slo.id)
    assert (left.total, left.bad, left.budget_remaining) == (100.0, 13.0, 0.0)
    [request] = await _requests("pending")
    return slo, request


async def _frozen_worker(client: AsyncClient, run) -> SloDefinition:
    slo, request = await _red_worker(client, run)
    decided = await client.post(f"/api/approvals/{request.id}", json={"approved": True})
    assert decided.json()["data"]["execution_status"] == "executed", decided.text
    assert (await storage.get_active_deploy_freeze(SERVICE)).started_by == AGENT
    return slo


async def _one_probe_and_more_failures(client: AsyncClient) -> None:
    """One good SERVER span, a health probe, a day ago, and 13 more failures in the steps and calls."""
    await _send(client, _ago(hours=25), good=1, kind=SpanKind.SERVER, operation="GET /health")
    await _send(client, _ago(minutes=5), errors=3, kind=SpanKind.INTERNAL, operation="step", in_a_request=True)
    await _send(client, _ago(minutes=5), errors=10, kind=SpanKind.CLIENT, operation="call", in_a_request=True)


async def _asked_to_lift(slo: SloDefinition, run) -> ApprovalRequest:
    """The probe makes the SLO count only the probe and the job's roots: 51, none bad, 100% left. The
    freeze holds, and a person is asked to lift it, with why."""
    for _ in range(3):
        await run()
    left = await storage.get_slo_budget(slo.id)
    assert (left.total, left.bad, left.budget_remaining) == (51.0, 0.0, 1.0)
    assert await storage.get_active_deploy_freeze(SERVICE) is not None
    assert await _rows("lift_deployment_freeze") == []
    assert left.sli_set == SliSet.SERVED
    [ask] = await _lift_requests("pending")
    assert (ask.agent_id, ask.description, ask.reasoning) == (
        AGENT, TITLE,
        "Its budget reads 100.0% left (measured over 1.3 of 30 days), but since the freeze its SLOs count only the "
        f"requests {SERVICE} serves, so the 100.0% may leave out the failures that froze it.",
    )
    assert (ask.params["sli_sets"], ask.params["recorded_sli_sets"]) == ({slo.id: "served"}, {slo.id: "all"})
    assert ask.approver_role == "operator"
    return ask


async def test_a_freeze_and_its_request_record_what_each_slo_counted(on, client: AsyncClient, run):
    slo, request = await _red_worker(client, run)
    assert (await storage.get_slo_budget(slo.id)).sli_set == SliSet.ALL
    assert request.params["sli_sets"] == {slo.id: "all"}

    decided = await client.post(f"/api/approvals/{request.id}", json={"approved": True})

    assert decided.json()["data"]["execution_status"] == "executed", decided.text
    assert (await storage.get_active_deploy_freeze(SERVICE)).sli_sets == {slo.id: "all"}


async def test_a_health_probe_on_a_red_workers_freeze_asks_a_person_to_lift_it(on, client: AsyncClient, run):
    slo = await _frozen_worker(client, run)
    await _one_probe_and_more_failures(client)

    ask = await _asked_to_lift(slo, run)

    for _ in range(3):  # asked once: it waits for the person
        await run()
    assert [a.id for a in await _lift_requests()] == [ask.id]
    assert await storage.get_active_deploy_freeze(SERVICE) is not None
    # The freeze status and the agent's page say it asks before lifting, rather than that it can't.
    status = (await client.get("/api/agents/error-budget-agent/freeze-status")).json()["data"]
    insights = (await client.get("/api/agents/error-budget-agent/insights")).json()["data"]
    for listed in (status["active_freezes"], insights["active_freezes"]):
        assert [(f["service"], f["lifts_by_itself"], f["asks_before_lifting"]) for f in listed] == [(SERVICE, False, True)]


async def test_approving_the_ask_lifts_the_freeze_and_it_isnt_asked_again(on, client: AsyncClient, run):
    slo = await _frozen_worker(client, run)
    await _one_probe_and_more_failures(client)
    ask = await _asked_to_lift(slo, run)

    decided = await client.post(f"/api/approvals/{ask.id}", json={"approved": True})

    assert decided.json()["data"]["execution_status"] == "executed", decided.text
    assert await storage.get_active_deploy_freeze(SERVICE) is None
    [lifted] = [r for r in await _rows("lift_deploy_freeze") if r.status == "executed"]  # the run's own row
    [decision] = [r for r in await _rows("lift_deploy_freeze") if r.status == "approved"]
    assert lifted.input_data["freeze_id"] == ask.params["freeze_id"]
    assert decision.approved_by
    assert lifted.description == f"Lifted the deployment freeze on {SERVICE}: approved by {decision.approved_by}."
    # Activity words the row from these two, as the audit API serves them.
    served = (await client.get("/api/audit", params={"agent": AGENT, "action": "lift_deploy_freeze"})).json()["data"]
    [row] = [r for r in served if r["status"] == "executed"]
    assert (row["service"], row["approved_by"]) == (SERVICE, decision.approved_by)
    for _ in range(2):
        await run()
    assert [a.id for a in await _lift_requests()] == [ask.id]


async def _freeze_status(client: AsyncClient) -> list[tuple[str, bool, bool]]:
    """(service, lifts_by_itself, asks_before_lifting) of each active freeze, from the freeze status, checked
    against the agent's insights, which serve the same."""
    status = (await client.get("/api/agents/error-budget-agent/freeze-status")).json()["data"]["active_freezes"]
    insights = (await client.get("/api/agents/error-budget-agent/insights")).json()["data"]["active_freezes"]
    flags = [(f["service"], f["lifts_by_itself"], f["asks_before_lifting"]) for f in status]
    assert [(f["service"], f["lifts_by_itself"], f["asks_before_lifting"]) for f in insights] == flags
    return flags


async def test_rejecting_the_ask_keeps_the_freeze_and_it_isnt_asked_again(on, client: AsyncClient, run):
    slo = await _frozen_worker(client, run)
    await _one_probe_and_more_failures(client)
    ask = await _asked_to_lift(slo, run)

    decided = await client.post(f"/api/approvals/{ask.id}", json={"approved": False})
    assert decided.status_code == 200, decided.text
    for _ in range(3):
        await run()

    assert await storage.get_active_deploy_freeze(SERVICE) is not None
    assert [(a.id, a.status.value) for a in await _lift_requests()] == [(ask.id, "rejected")]
    assert await _rows("lift_deployment_freeze") == []
    # It won't ask again, so the page says only a person lifts it, not that the agent asks.
    assert await _freeze_status(client) == [(SERVICE, False, False)]


async def test_an_approval_refused_under_the_lift_line_asks_again_once_the_budget_recovers(on, client: AsyncClient, run):
    """Asked at 100% left. 427 good and 22 failed job runs, INTERNAL roots counted beside the probe: 500
    and 22, 25 allowed, 12% left, between the red line and the lift line, so the ask waits. Approved there,
    the budget read again is under the lift line and nothing lifts. That answer doesn't stand for the
    freeze: 2,000 good job runs later, 2,500 and 22, 125 allowed, 82.4% left, the agent asks again, with
    the new figure, once."""
    slo = await _frozen_worker(client, run)
    await _one_probe_and_more_failures(client)
    ask = await _asked_to_lift(slo, run)
    await _send(client, _ago(minutes=4), good=427, errors=22, kind=SpanKind.INTERNAL, operation="job")
    for _ in range(2):
        await run()
    left = await storage.get_slo_budget(slo.id)
    assert (left.total, left.bad, round(left.budget_remaining, 4)) == (500.0, 22.0, 0.12)
    assert (await storage.get_approval(ask.id)).status.value == "pending"

    decided = (await client.post(f"/api/approvals/{ask.id}", json={"approved": True})).json()["data"]

    assert (decided["execution_status"], decided["execution_result"]) == (
        "failed", f"Nothing lifted: {SERVICE}'s budget fell back to 15% or less.",
    )
    assert await storage.get_active_deploy_freeze(SERVICE) is not None
    assert await _freeze_status(client) == [(SERVICE, False, True)]
    await _send(client, _ago(minutes=3), good=2000, kind=SpanKind.INTERNAL, operation="job")
    for _ in range(2):
        await run()
    left = await storage.get_slo_budget(slo.id)
    assert (left.total, left.bad, round(left.budget_remaining, 4)) == (2500.0, 22.0, 0.824)
    assert await storage.get_active_deploy_freeze(SERVICE) is not None
    assert await _rows("lift_deployment_freeze") == []
    [again] = await _lift_requests("pending")
    assert (again.params["freeze_id"], again.reasoning) == (
        ask.params["freeze_id"],
        "Its budget reads 82.4% left (measured over 1.3 of 30 days), but since the freeze its SLOs count only the "
        f"requests {SERVICE} serves, so the 82.4% may leave out the failures that froze it.",
    )
    await run()
    assert sorted((a.id, a.status.value) for a in await _lift_requests()) == sorted([(ask.id, "approved"), (again.id, "pending")])


async def test_an_approval_landing_as_the_budget_turns_red_lifts_nothing_and_asks_again_once_recovered(
    on, client: AsyncClient, run, heuristic_slo_agent, isolated_test_tenant,
):
    """Asked at 100% left; 10 failed job runs take it to 61 and 10, 0% left. The SLO agent saves that, and
    the person approves before the Error Budget agent's next cycle would have closed the ask: nothing
    lifts. While it's red the agent asks nothing; 2,000 good job runs later, 2,061 and 10, 103.05 allowed,
    90.3% left, it asks again."""
    slo = await _frozen_worker(client, run)
    await _one_probe_and_more_failures(client)
    ask = await _asked_to_lift(slo, run)
    await _send(client, _ago(minutes=4), errors=10, kind=SpanKind.INTERNAL, operation="job")
    await derive_pass.derive_tenant(isolated_test_tenant)
    heuristic_slo_agent._last_fingerprint_by_tenant.clear()
    await heuristic_slo_agent.run_cycle()
    left = await storage.get_slo_budget(slo.id)
    assert (left.total, left.bad, left.budget_remaining) == (61.0, 10.0, 0.0)

    decided = (await client.post(f"/api/approvals/{ask.id}", json={"approved": True})).json()["data"]

    assert (decided["execution_status"], decided["execution_result"]) == (
        "failed", f"Nothing lifted: {SERVICE}'s budget fell back to 15% or less.",
    )
    for _ in range(2):
        await run()
    assert await storage.get_active_deploy_freeze(SERVICE) is not None
    assert [(a.id, a.status.value) for a in await _lift_requests()] == [(ask.id, "approved")]
    await _send(client, _ago(minutes=3), good=2000, kind=SpanKind.INTERNAL, operation="job")
    for _ in range(2):
        await run()
    assert await storage.get_active_deploy_freeze(SERVICE) is not None
    [again] = await _lift_requests("pending")
    assert again.reasoning.split(",")[0] == "Its budget reads 90.3% left (measured over 1.3 of 30 days)"


async def test_an_approval_on_a_budget_red_by_the_services_own_line_lifts_nothing(
    on, client: AsyncClient, run, heuristic_slo_agent, isolated_test_tenant,
):
    """The service's own red line, 30% (set through the API), is over the lift line, 15%. Asked at 100%
    left; 429 good and 20 failed job runs take it to 500 and 20, 25 allowed, 20% left: red by its own
    line, where the agent doesn't lift. The SLO agent saves that and the person approves before the Error
    Budget agent's next cycle: nothing lifts, and the agent asks for no new freeze."""
    slo = await _frozen_worker(client, run)
    await _one_probe_and_more_failures(client)
    ask = await _asked_to_lift(slo, run)
    put = await client.put(
        f"/api/error-budget/services/{SERVICE}/thresholds", json={"green": 0.6, "yellow": 0.45, "orange": 0.3},
    )
    assert put.status_code == 200, put.text
    await _send(client, _ago(minutes=4), good=429, errors=20, kind=SpanKind.INTERNAL, operation="job")
    await derive_pass.derive_tenant(isolated_test_tenant)
    heuristic_slo_agent._last_fingerprint_by_tenant.clear()
    await heuristic_slo_agent.run_cycle()
    left = await storage.get_slo_budget(slo.id)
    assert (left.total, left.bad, round(left.budget_remaining, 4)) == (500.0, 20.0, 0.2)

    decided = (await client.post(f"/api/approvals/{ask.id}", json={"approved": True})).json()["data"]

    assert (decided["execution_status"], decided["execution_result"]) == (
        "failed", f"Nothing lifted: {SERVICE}'s budget fell back to 30% or less.",
    )
    for _ in range(3):
        await run()
    assert await storage.get_active_deploy_freeze(SERVICE) is not None
    assert [r.status.value for r in await _requests()] == ["approved"]  # the freeze's own, from before
    assert await _rows("lift_deployment_freeze") == []


async def test_the_same_worker_with_what_it_counts_unchanged_lifts_by_itself(on, client: AsyncClient, run):
    """No probe: 400 more good job runs, so it still counts every span. 500 spans, 13 bad, 25 allowed:
    1 - 13/25 = 0.48 left, over the lift line, and the agent lifts its own freeze, as before."""
    await _frozen_worker(client, run)
    await _send(client, _ago(minutes=5), good=400, kind=SpanKind.INTERNAL, operation="job")

    await run()

    assert await storage.get_active_deploy_freeze(SERVICE) is None
    [lifted] = await _rows("lift_deployment_freeze")
    assert (lifted.status, lifted.input_data["budget_remaining"]) == ("executed", pytest.approx(0.48))
    assert await _lift_requests() == []


async def test_a_waiting_request_on_a_worker_whose_set_changed_stays_waiting(on, client: AsyncClient, run):
    """Red and asking; then the probe: 51 and none bad read recovered, but the request stays for the person."""
    slo, request = await _red_worker(client, run)
    await _send(client, _ago(hours=25), good=1, kind=SpanKind.SERVER, operation="GET /health")

    for _ in range(3):
        await run()

    left = await storage.get_slo_budget(slo.id)
    assert (left.total, left.bad, left.budget_remaining) == (51.0, 0.0, 1.0)
    assert [r.id for r in await _requests("pending")] == [request.id]
    assert await _rows("close_freeze_request") == []


async def test_a_waiting_request_on_a_worker_counting_the_same_closes_as_before(on, client: AsyncClient, run):
    """Red and asking; then 400 good job runs: 0.48 left, the same set, and the request closes."""
    _, request = await _red_worker(client, run)
    await _send(client, _ago(minutes=5), good=400, kind=SpanKind.INTERNAL, operation="job")

    await run()

    assert await _requests("pending") == []
    [closed] = await _requests("expired")
    assert (closed.id, closed.closed_reason) == (request.id, "budget recovered")


async def test_a_freeze_from_before_the_rule_on_a_service_that_serves_asks_a_person(on, client: AsyncClient, run):
    """The upgrade: a freeze the agent raised before the rule (no record, so every span), on an operation
    whose 20 failed calls out under its name made it red. Now it counts what it serves: 100, none bad."""
    await _past_warm_up()
    await _send(client, _ago(days=2), good=100)
    await _send(client, _ago(hours=2), http_500=20, kind=SpanKind.CLIENT, in_a_request=True)
    slo = await save_slo(SloType.AVAILABILITY, 0.95, SERVICE, "POST /pay")
    await storage.start_deploy_freeze(SERVICE, reason="Enforce deployment freeze", started_by=AGENT)

    for _ in range(3):
        await run()

    left = await storage.get_slo_budget(slo.id)
    assert (left.total, left.bad, left.budget_remaining) == (100.0, 0.0, 1.0)
    assert await storage.get_active_deploy_freeze(SERVICE) is not None
    assert await _rows("lift_deployment_freeze") == []
    assert left.sli_set == SliSet.SERVED
    [ask] = await _lift_requests("pending")
    assert ask.reasoning.startswith(
        f"Its budget reads 100.0% left (measured over 2 of 30 days), but since the freeze its SLOs count only the requests {SERVICE} serves",
    )
    assert ask.params["recorded_sli_sets"] is None


async def test_a_freeze_raised_while_it_served_asks_a_person_once_it_counts_every_span_again(on, client: AsyncClient, run):
    """The other way: frozen while its SLO counted what it served, and now nothing it serves is in the
    lookback, so its good calls count: 400, none bad. The words say how long the store looked."""
    await _past_warm_up()
    await _send(client, _ago(days=2), good=400, kind=SpanKind.CLIENT, in_a_request=True)
    slo = await save_slo(SloType.AVAILABILITY, 0.95, SERVICE, "POST /pay")
    await storage.start_deploy_freeze(SERVICE, reason="Enforce deployment freeze", started_by=AGENT, sli_sets={slo.id: "served"})

    for _ in range(3):
        await run()

    left = await storage.get_slo_budget(slo.id)
    assert (left.total, left.bad, left.budget_remaining, left.sli_set, left.entry_lookback_days) == (400.0, 0.0, 1.0, SliSet.ALL, 90)
    assert await storage.get_active_deploy_freeze(SERVICE) is not None
    [ask] = await _lift_requests("pending")
    assert (ask.description, ask.reasoning) == (
        TITLE,
        "Its budget reads 100.0% left (measured over 2 of 30 days), but POST /pay hasn't served a request in 90 days, "
        f"so its SLOs count every span again, and its successful calls may hide the failures that froze {SERVICE}.",
    )


async def _red_on_pay_with_a_quiet_route(client: AsyncClient, run) -> tuple[SloDefinition, SloDefinition]:
    """POST /pay red on 20 failed requests of 120, 0% left; a person's SLO on GET /v2/items, which
    nothing has called yet, so it reads No data and sets no zone."""
    await _past_warm_up()
    await _send(client, _ago(hours=30), good=100, http_500=20)
    pay = await save_slo(SloType.AVAILABILITY, 0.95, SERVICE, "POST /pay")
    items = await save_slo(SloType.AVAILABILITY, 0.95, SERVICE, "GET /v2/items")
    for _ in range(3):
        await run()
    assert (await storage.get_slo_budget(items.id)).has_data is False
    return pay, items


async def _items_starts_serving_and_pay_recovers(client: AsyncClient, run) -> None:
    """50 good GET /v2/items requests, its first, and 2,000 good POST /pay ones: 2,120 and 20 bad, 81.1% left."""
    await _send(client, _ago(minutes=5), good=50, operation="GET /v2/items")
    await _send(client, _ago(minutes=5), good=2000)
    for _ in range(3):
        await run()


async def test_an_slo_with_no_data_when_it_froze_that_starts_serving_leaves_the_lift_to_the_agent(on, client: AsyncClient, run):
    """GET /v2/items set no zone when it froze, and starting to serve only adds a budget to the least one
    left: nothing the freeze rested on changed, so it lifts by itself, as on main."""
    pay, items = await _red_on_pay_with_a_quiet_route(client, run)
    [request] = await _requests("pending")
    assert request.params["sli_sets"] == {pay.id: "served"}
    decided = await client.post(f"/api/approvals/{request.id}", json={"approved": True})
    assert decided.json()["data"]["execution_status"] == "executed", decided.text

    await _items_starts_serving_and_pay_recovers(client, run)

    assert (await storage.get_slo_budget(items.id)).sli_set == SliSet.SERVED
    assert await storage.get_active_deploy_freeze(SERVICE) is None
    [lifted] = await _rows("lift_deployment_freeze")
    assert (lifted.status, lifted.input_data["budget_remaining"]) == ("executed", pytest.approx(0.8113, abs=1e-4))
    assert await _lift_requests() == []


async def test_a_waiting_request_closes_when_an_slo_with_no_data_starts_serving(on, client: AsyncClient, run):
    """The same, with the freeze request still waiting: it closes on the recovery."""
    await _red_on_pay_with_a_quiet_route(client, run)
    [request] = await _requests("pending")

    await _items_starts_serving_and_pay_recovers(client, run)

    [closed] = await _requests("expired")
    assert (closed.id, closed.closed_reason) == (request.id, "budget recovered")


async def _frozen_while_legacy_served(client: AsyncClient, run) -> tuple[SloDefinition, SloDefinition]:
    """POST /pay serves 2,000 good requests; a freeze recorded as raised while POST /legacy served too,
    its last request since past the lookback."""
    await _past_warm_up()
    await _send(client, _ago(hours=30), good=2000)
    pay = await save_slo(SloType.AVAILABILITY, 0.95, SERVICE, "POST /pay")
    legacy = await save_slo(SloType.AVAILABILITY, 0.95, SERVICE, "POST /legacy")
    await storage.start_deploy_freeze(
        SERVICE, reason="Enforce deployment freeze", started_by=AGENT, sli_sets={pay.id: "served", legacy.id: "served"},
    )
    return pay, legacy


async def test_a_retired_route_reading_no_data_leaves_the_lift_to_the_agent(on, client: AsyncClient, run):
    """POST /legacy has no spans now: No data whatever it counts, so its set is nothing the lift rests on."""
    _, legacy = await _frozen_while_legacy_served(client, run)

    for _ in range(3):
        await run()

    assert (await storage.get_slo_budget(legacy.id)).has_data is False
    assert await storage.get_active_deploy_freeze(SERVICE) is None
    assert await _lift_requests() == []


async def test_a_retired_route_still_calling_out_asks_and_names_it(on, client: AsyncClient, run):
    """POST /legacy's 400 good calls out under its name count now: the ask names it, not the whole
    service, which serves on."""
    _, legacy = await _frozen_while_legacy_served(client, run)
    await _send(client, _ago(hours=30), good=400, kind=SpanKind.CLIENT, operation="POST /legacy")

    for _ in range(3):
        await run()

    left = await storage.get_slo_budget(legacy.id)
    assert (left.total, left.bad, left.sli_set) == (400.0, 0.0, SliSet.ALL)
    assert await storage.get_active_deploy_freeze(SERVICE) is not None
    [ask] = await _lift_requests("pending")
    assert ask.reasoning == (
        "Its budget reads 100.0% left (measured over 1.3 of 30 days), but POST /legacy hasn't served a request in "
        f"90 days, so its SLOs count every span again, and its successful calls may hide the failures that froze {SERVICE}."
    )


async def _frozen_while_pay_served(client: AsyncClient, *, calls_out: bool) -> tuple[SloDefinition, SloDefinition]:
    """POST /pay served 100 requests 30 hours ago, 20 of them failed, outside its 1-day window; GET /status
    served 500 good ones. A freeze recorded as raised while both served. With ``calls_out``, 40 failed
    calls out under POST /pay's name 5 minutes ago: over every span, as on main, it reads 40 and 40 bad."""
    await _past_warm_up()
    await _send(client, _ago(hours=30), good=100, errors=20)
    if calls_out:
        await _send(client, _ago(minutes=5), errors=40, kind=SpanKind.CLIENT)
    await _send(client, _ago(hours=30), good=500, operation="GET /status")
    pay = SloDefinition(
        id=str(uuid.uuid4()), name="POST /pay availability", service_name=SERVICE, operation_name="POST /pay",
        slo_type=SloType.AVAILABILITY, target=0.95, window_days=1,
    )
    await storage.save_slo(pay)
    status = await save_slo(SloType.AVAILABILITY, 0.95, SERVICE, "GET /status")
    await storage.start_deploy_freeze(
        SERVICE, reason="Enforce deployment freeze", started_by=AGENT, sli_sets={pay.id: "served", status.id: "served"},
    )
    return pay, status


async def test_a_red_operation_that_stops_serving_while_its_calls_go_on_asks_a_person(on, client: AsyncClient, run):
    """POST /pay's SLO counts what it serves, none of it in its window: No data, stopped_serving, out of the
    zone, and the service reads healthy on GET /status alone. Its failed calls go on, which main counts, so
    there the freeze holds; here the lift goes to a person, saying why."""
    pay, status = await _frozen_while_pay_served(client, calls_out=True)

    for _ in range(3):
        await run()

    left = await storage.get_slo_budget(pay.id)
    assert (left.has_data, left.status_reason, left.sli_set) == (False, "stopped_serving", SliSet.SERVED)
    assert (await storage.get_slo_budget(status.id)).budget_remaining == 1.0
    assert await storage.get_active_deploy_freeze(SERVICE) is not None
    assert await _rows("lift_deployment_freeze") == []
    [ask] = await _lift_requests("pending")
    assert (ask.description, ask.reasoning) == (
        TITLE,
        "Its budget reads 100.0% left (measured over 1.3 of 30 days), but POST /pay served no requests in its SLO's "
        f"window, so the failures that froze {SERVICE} aren't counted any more.",
    )


async def test_a_red_operation_with_no_spans_in_its_window_drops_out_as_before(on, client: AsyncClient, run):
    """No calls out either: POST /pay has no spans in its window, so it reads No data (no_requests) over every
    span too, and the freeze lifts by itself on GET /status, as on main."""
    pay, _ = await _frozen_while_pay_served(client, calls_out=False)

    for _ in range(3):
        await run()

    assert (await storage.get_slo_budget(pay.id)).status_reason == "no_requests"
    assert await storage.get_active_deploy_freeze(SERVICE) is None
    [lifted] = await _rows("lift_deployment_freeze")
    assert (lifted.status, lifted.input_data["budget_remaining"]) == ("executed", 1.0)
    assert await _lift_requests() == []


async def _a_person_asks_through_the_chat_tool(tenant_id: str) -> None:
    out = await _tool_lift_deploy_freeze(
        DeployFreezeInput(service=SERVICE, reason="please lift"), ToolCallContext(tenant_id=tenant_id, person="pat"),
    )
    assert out.executed is False


@pytest.mark.parametrize("tool_answer", ["pending", "rejected"])
async def test_a_lift_asked_for_through_the_chat_tool_after_a_rejected_ask_asks_nothing_more(
    on, client: AsyncClient, run, isolated_test_tenant, tool_answer,
):
    """The agent's ask rejected, then a person's own through the chat tool, answered or not: the agent
    has asked about this freeze, and doesn't again."""
    slo = await _frozen_worker(client, run)
    await _one_probe_and_more_failures(client)
    ask = await _asked_to_lift(slo, run)
    decided = await client.post(f"/api/approvals/{ask.id}", json={"approved": False})
    assert decided.status_code == 200, decided.text
    await _a_person_asks_through_the_chat_tool(isolated_test_tenant)
    [tool] = [a for a in await _lift_requests("pending") if "freeze_id" not in a.params]
    if tool_answer == "rejected":
        decided = await client.post(f"/api/approvals/{tool.id}", json={"approved": False})
        assert decided.status_code == 200, decided.text

    for _ in range(3):
        await run()

    assert sorted((a.id, a.status.value) for a in await _lift_requests()) == sorted([(ask.id, "rejected"), (tool.id, tool_answer)])
    assert await storage.get_active_deploy_freeze(SERVICE) is not None


async def test_a_lift_asked_for_through_the_chat_tool_while_the_ask_waits_asks_nothing_more(
    on, client: AsyncClient, run, isolated_test_tenant,
):
    """The agent's ask still waiting when a person asks through the chat tool: no second ask."""
    slo = await _frozen_worker(client, run)
    await _one_probe_and_more_failures(client)
    ask = await _asked_to_lift(slo, run)
    await _a_person_asks_through_the_chat_tool(isolated_test_tenant)

    for _ in range(3):
        await run()

    pending = await _lift_requests("pending")
    assert sorted(a.params.get("freeze_id", "tool") for a in pending) == sorted([ask.params["freeze_id"], "tool"])
