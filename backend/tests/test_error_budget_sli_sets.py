"""The Error Budget agent on a change in what an SLO counts (#353), from saved budgets.

    a freeze records each SLO's set ──▶ a budget now counts another ──▶ the lift asks a person, once a
    freeze, with why: count only what it serves, or every span again over the store's own lookback
    an approved ask for a freeze that ended meanwhile lifts nothing
    the freeze status says a freeze on a change doesn't lift by itself

The end-to-end cases, through OTLP ingest on every store, are tests/telemetry_store/test_freezes_and_what_slos_count.py.
"""

from __future__ import annotations

import pytest

from agenttel_server.agents.error_budget import agent as agent_module
from agenttel_server.agents.error_budget.service_budgets import active_freezes, set_change
from agenttel_server.agents.registry import agent_registry
from agenttel_server.data.storage import storage
from agenttel_server.models.approval import ApprovalDecision
from agenttel_server.models.audit import AuditQuery
from agenttel_server.models.slo import SloBudget, SloDefinition
from agenttel_server.models.telemetry_store import SliSet
from agenttel_server.platform.approval import approval_workflow
from tests.test_freeze_request_closing import (
    SERVICE,
    _agent,
    _cycle,
    _freeze_request,
    _no_llm,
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
    7 days back (Postgres's raw retention) for a request it served."""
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
        "failed", f"{SERVICE} isn't under the freeze this asked to lift any more: nothing was lifted",
    )
    assert (await storage.get_active_deploy_freeze(SERVICE)).id == newer.id


async def test_the_freeze_status_says_one_on_a_change_doesnt_lift_by_itself(agent):
    slo = await _slo()
    await _left(slo, 0.9, SliSet.SERVED)
    await storage.start_deploy_freeze(SERVICE, reason="r", started_by=AGENT, sli_sets={slo.id: "all"})
    [listed] = await active_freezes()
    assert listed["lifts_by_itself"] is False

    await _left(slo, 0.9, SliSet.ALL)
    [listed] = await active_freezes()
    assert listed["lifts_by_itself"] is True


async def test_a_waiting_request_asked_on_what_its_slo_counted_then_stays_on_a_change(agent):
    """A request records its SLOs' sets; recovered on another set, it waits for the person."""
    slo = await _slo()
    await _left(slo, 0.9, SliSet.SERVED)
    request = await _freeze_request(sli_sets={slo.id: "all"})

    await _cycle(agent)

    assert (await storage.get_approval(request)).status.value == "pending"


def test_a_change_either_way():
    counted = {"a": {"set": "served", "lookback_days": 90}, "b": {"set": "all", "lookback_days": 90}}
    assert set_change({"a": "served", "b": "all"}, counted) is None
    assert set_change(None, counted).to_served is True  # no record: every span
    assert set_change({"a": "served", "b": "served"}, counted) == set_change({"b": "served"}, counted)
    assert (set_change({"b": "served"}, counted).to_served, set_change({"b": "served"}, counted).lookback_days) == (False, 90)
    assert set_change({"c": "served"}, counted) is None  # an SLO it named is gone; the others weren't named
