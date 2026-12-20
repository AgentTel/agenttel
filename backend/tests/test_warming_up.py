"""Budgets warm up for their first 24 hours of history.

    history starts at the SLO's own first request, never before the store began: the point
    its covered_from has, not its service's first sighting
    under 24 h ──▶ SloBudget.warming_up ──▶ shown, but no zone, budget warning or freeze
    burn alerts don't wait for it: a row fires once its own long window is held
    a critical one firing on a warming budget holds its service's deploys (warming_up_holds): the answer
    to "Can I deploy?" alone, never a zone, warning, freeze or request

Before, a new install measured budgets over minutes of data: they swung (10 % → 25 % →
22 % → 32 % in five minutes), the zone flipped every minute, and the bell got a budget
warning a minute.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agenttel_server.agents.coordinator import AgentMessage, coordinator
from agenttel_server.agents.error_budget import ErrorBudgetAgent
from agenttel_server.agents.error_budget.agent import NO_ZONE_REASON
from agenttel_server.agents.error_budget.policy import get_deployment_policy
from agenttel_server.agents.error_budget.service_budgets import summarize, warming_up_services
from agenttel_server.agents.error_budget.tools import DeploySafetyInput, _tool_check_deploy_safety
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentConfig, AgentStatus
from agenttel_server.models.audit import AuditQuery
from agenttel_server.models.capabilities import ToolCallContext
from agenttel_server.models.service import Service
from agenttel_server.models.slo import SloBudget, SloDefinition, SloType
from agenttel_server.models.telemetry_store import RetentionSettings
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.slo.measure import measure_slos, warm_up_start
from agenttel_server.platform.telemetry_store.series import MINUTE, floor_to
from tests.sli_traffic import OPERATION, write_traffic


def _ago(**delta) -> datetime:
    return datetime.now(timezone.utc) - timedelta(**delta)


async def _service(first_seen: datetime) -> str:
    name = f"svc-{uuid.uuid4().hex[:8]}"
    await storage.save_service(Service(name=name, first_seen=first_seen, last_seen=datetime.now(timezone.utc)))
    return name


async def _slo(service: str, target: float = 0.999) -> SloDefinition:
    slo = SloDefinition(
        id=str(uuid.uuid4()), name=f"{service}-availability", service_name=service, operation_name=OPERATION,
        slo_type=SloType.AVAILABILITY, target=target, window_days=30,
        created_at=_ago(days=30),
    )
    await storage.save_slo(slo)
    return slo


# --- measurement --------------------------------------------------------------------------------


async def test_a_service_first_seen_hours_ago_warms_up(memory_telemetry_store):
    service = await _service(first_seen=_ago(hours=2))
    slo = await _slo(service)
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=1000, errors=5)

    budget = (await measure_slos(get_tenant_id(), [slo]))[slo.id].budget

    assert budget.has_data and budget.warming_up


async def test_a_service_with_days_of_history_doesnt(memory_telemetry_store):
    service = await _service(first_seen=_ago(days=3))
    slo = await _slo(service)
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=1, at=_ago(days=2))
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=1000, errors=5)

    budget = (await measure_slos(get_tenant_id(), [slo]))[slo.id].budget

    assert budget.has_data and not budget.warming_up


async def test_no_data_is_never_warming_up(memory_telemetry_store):
    slo = await _slo(await _service(first_seen=_ago(minutes=5)))

    budget = (await measure_slos(get_tenant_id(), [slo]))[slo.id].budget

    assert not budget.has_data and not budget.warming_up


def test_warm_up_starts_at_the_slos_own_first_request():
    first, began, lookback = _ago(hours=3), _ago(days=30), _ago(days=90)
    assert warm_up_start(first, began, lookback) == first  # its own first request, after the store began
    assert warm_up_start(first, None, None) == first
    switched = _ago(hours=5)  # an older key on a store that began 5 h ago: from the store's start
    assert warm_up_start(_ago(days=40), switched, lookback) == floor_to(switched, MINUTE)
    assert warm_up_start(None, began, lookback) is None  # nothing served, nothing to warm up


def test_a_first_request_within_a_day_of_a_cut_isnt_one():
    """Retention (or the lookback) cut the store's history: a first request in the day after the cut can't
    be told from an older key's, so nothing warms up. A store that began after the cut has nothing older."""
    first = _ago(hours=3)
    assert warm_up_start(first, None, _ago(hours=20)) is None
    assert warm_up_start(first, None, _ago(days=2)) == first
    assert warm_up_start(first, _ago(hours=10), _ago(hours=20)) == first


async def test_retention_doesnt_warm_a_long_lived_service_up(memory_telemetry_store):
    service = await _service(first_seen=_ago(days=400))
    slo = await _slo(service)
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=1000, errors=5)
    await memory_telemetry_store.apply_retention(RetentionSettings(raw_days=1))

    budget = (await measure_slos(get_tenant_id(), [slo]))[slo.id].budget

    assert budget.covered_from is not None and not budget.warming_up


# --- the Error Budget agent -----------------------------------------------------------------------


@pytest.fixture
def eb_agent(monkeypatch):
    def no_llm(*args, **kwargs):
        raise RuntimeError("no LLM in this test")

    monkeypatch.setattr("agenttel_server.agents.error_budget.agent.get_provider_for_scope", no_llm)
    agent = ErrorBudgetAgent()
    agent.status = AgentStatus.RUNNING
    agent.config = AgentConfig(policy="require-approval")
    return agent


@pytest.mark.parametrize("warming_up", [True, False])
async def test_a_warming_budget_raises_no_warning_or_freeze(eb_agent, warming_up):
    service = await _service(first_seen=_ago(hours=1 if warming_up else 72))
    slo = await _slo(service)

    taken = []
    for _ in range(3):
        await storage.save_slo_budget(SloBudget(
            slo_id=slo.id, budget_remaining=0.05, burn_rate=3.0, warming_up=warming_up,
        ))
        taken += await eb_agent.run_cycle()

    budget_actions = {a.action_type for a in taken if a.params.get("service") == service}
    if warming_up:
        assert not budget_actions & {"budget_warning", "enforce_deployment_freeze"}, budget_actions
    else:
        assert budget_actions & {"budget_warning", "enforce_deployment_freeze"}, budget_actions


# A critical burn alert firing on a budget, as the saved budget holds it
CRITICAL = {
    "severity": "critical", "threshold": 14.4, "long_window_hours": 1.0, "short_window_minutes": 5.0,
    "long_burn_rate": 158.0, "short_burn_rate": 160.0, "covered": True,
}


def _held_budget(slo_id: str, remaining: float = 0.0, **over) -> SloBudget:
    """A budget 40 minutes into its history, warming up, with a critical burn alert firing at 158×."""
    now = datetime.now(timezone.utc)
    return SloBudget(**{
        "slo_id": slo_id, "budget_remaining": remaining, "burn_rate": 158.0, "warming_up": True,
        "warming_up_until": now + timedelta(hours=23, minutes=20), "covered_from": now - timedelta(minutes=40),
        "computed_at": now, "firing_alert": CRITICAL, **over,
    })


async def test_a_held_service_gets_no_zone_warning_freeze_request_or_audit_row(eb_agent):
    """Guard: a budget still warming up that holds deploys (a critical alert, every request failing) changes
    nothing the agent's own cycle does: it holds only the answer to "Can I deploy?"."""
    service = await _service(first_seen=_ago(hours=1))
    slo = await _slo(service)

    taken = []
    for _ in range(3):
        await storage.save_slo_budget(_held_budget(slo.id))
        taken += await eb_agent.run_cycle()

    assert [a.action_type for a in taken if a.params.get("service") == service] == []
    assert service not in {s["service"] for s in (await eb_agent.observe()).get("service_summaries", [])}
    assert await storage.get_active_deploy_freeze(service) is None
    assert [r for r in await storage.list_approvals() if r.params.get("service") == service] == []
    page = await storage.query_audit_entries(AuditQuery(agent_id="error-budget-agent", service=service))
    assert page.entries == []


def _def(slo_id: str, service: str = "checkout") -> SloDefinition:
    return SloDefinition(id=slo_id, name=slo_id, service_name=service, slo_type=SloType.AVAILABILITY, target=0.999)


def test_which_warming_budget_holds_a_service():
    """New function. The least budget left, then the fastest burn, then the one made first (listed first);
    a burn alert under critical, no data or too few bad requests hold nothing."""
    from agenttel_server.agents.error_budget.service_budgets import warming_up_holds

    slos = [_def("a"), _def("b"), _def("c"), _def("d"), _def("e", "cart"), _def("f", "cart"), _def("g", "search")]
    budgets = {
        "a": _held_budget("a", 0.2, burn_rate=10.0),
        "b": _held_budget("b", 0.1, burn_rate=5.0),
        "c": _held_budget("c", 0.1, burn_rate=9.0),
        "d": _held_budget("d", 0.1, burn_rate=9.0),
        "e": _held_budget("e", 0.0, burn_rate=None),
        "f": _held_budget("f", 0.0, burn_rate=1.0),
        "g": _held_budget("g", 0.3, firing_alert={**CRITICAL, "severity": "high"}),
    }

    holds = warming_up_holds(slos, budgets)

    assert {s: h.slo_id for s, h in holds.items()} == {"checkout": "c", "cart": "f"}
    assert holds["checkout"].params == {"budget_remaining": 0.1, "burn_rate": 9.0, "budget_span": "40 minutes of 30 days"}
    for over in ({"has_data": False}, {"low_traffic": True}, {"warming_up": False}):
        assert warming_up_holds([_def("x")], {"x": _held_budget("x", **over)}) == {}, over
    assert warming_up_holds([_def("x")], {"x": _held_budget("x", 0.3, firing_alert=None)}) == {}


# --- the check_deploy_safety tool ----------------------------------------------------------------


async def _deploy_tool(service: str):
    return await _tool_check_deploy_safety(
        DeploySafetyInput(service=service), ToolCallContext(tenant_id="ignored", caller_agent_id="error-budget-agent"),
    )


@pytest.fixture
def eb_agent_answers(monkeypatch):
    agent = ErrorBudgetAgent()

    async def ask(message: AgentMessage) -> SimpleNamespace:
        return SimpleNamespace(data=await agent.handle_message(message), success=True, status="ok", error=None)

    monkeypatch.setattr(coordinator, "send", ask)


REASON = "Its budget is down to 0% left (measured over 40 minutes of 30 days), burning at 158× over the last hour"


@pytest.mark.parametrize("older", [None, 0.9, 0.4, 0.2])
async def test_the_deploy_tool_blocks_a_held_service_with_its_budget(eb_agent_answers, older):
    """Blocked, with no zone, the holding budget, its span and the red policy, beside no older SLO or one in
    green, yellow or orange; its written answer says the figure once, with one full stop."""
    service = await _service(first_seen=_ago(hours=1))
    if older is not None:
        mature = await _slo(service)
        await storage.save_slo_budget(SloBudget(slo_id=mature.id, budget_remaining=older, burn_rate=0.5))
    slo = await _slo(service)
    await storage.save_slo_budget(_held_budget(slo.id))

    output = await _deploy_tool(service)

    assert (output.can_deploy, output.zone, output.budget_remaining) == (False, None, 0.0)
    assert (output.reason, output.measured_over) == (REASON, "40 minutes of 30 days")
    assert output.policy == get_deployment_policy("red")
    synthesis = output.to_synthesis()
    assert synthesis.evidence == [
        f"Deploy is blocked for {service} because its budget is down to 0% left (measured over 40 minutes of "
        "30 days), burning at 158× over the last hour."
    ]
    assert await storage.get_active_deploy_freeze(service) is None


async def test_the_deploy_tool_keeps_its_answer_for_a_frozen_or_red_held_service(eb_agent_answers):
    """Guard: frozen, or red by an older SLO, the tool answers as before beside a holding budget."""
    red, frozen = await _service(first_seen=_ago(days=3)), await _service(first_seen=_ago(days=3))
    for service, left in ((red, 0.05), (frozen, 0.9)):
        mature = await _slo(service)
        await storage.save_slo_budget(SloBudget(slo_id=mature.id, budget_remaining=left, burn_rate=0.5))
        await storage.save_slo_budget(_held_budget((await _slo(service)).id))
    await storage.start_deploy_freeze(frozen, reason="release train", started_by="alice")

    on_red, on_frozen = await _deploy_tool(red), await _deploy_tool(frozen)

    assert (on_red.zone, on_red.budget_remaining) == ("red", 0.05)
    assert on_red.reason.startswith("Budget critically low (5.0% remaining)")
    assert (on_frozen.can_deploy, on_frozen.zone, on_frozen.budget_remaining) == (False, "green", 0.9)
    assert on_frozen.reason == "Deployment freeze started by alice: release train"


async def test_the_deploy_tool_blocks_a_spent_warming_budget_with_no_alert(eb_agent_answers):
    service = await _service(first_seen=_ago(hours=1))
    await storage.save_slo_budget(_held_budget((await _slo(service)).id, firing_alert=None, burn_rate=None))

    output = await _deploy_tool(service)

    assert (output.can_deploy, output.zone, output.budget_remaining) == (False, None, 0.0)
    assert output.to_synthesis().evidence == [
        f"Deploy is blocked for {service} because its budget is down to 0% left (measured over 40 minutes of "
        "30 days), with no requests in the last hour."
    ]


def test_a_spent_warming_budget_holds_with_no_alert():
    """New function. Spent, with no alert firing any more; not on too few bad requests, nor with budget left."""
    from agenttel_server.agents.error_budget.service_budgets import warming_up_holds

    assert set(warming_up_holds([_def("x")], {"x": _held_budget("x", 0.0, firing_alert=None)})) == {"checkout"}
    assert warming_up_holds([_def("x")], {"x": _held_budget("x", 0.0, firing_alert=None, low_traffic=True)}) == {}
    assert warming_up_holds([_def("x")], {"x": _held_budget("x", 0.01, firing_alert=None)}) == {}


@pytest.mark.parametrize("over", [
    pytest.param({"firing_alert": None, "budget_remaining": 0.4}, id="nothing wrong"),
    pytest.param({"firing_alert": {**CRITICAL, "severity": "high"}, "budget_remaining": 0.4}, id="a high alert"),
    pytest.param({"has_data": False}, id="no data"),
    pytest.param({"low_traffic": True}, id="too few bad requests"),
])
async def test_the_deploy_tool_keeps_its_answer_for_a_warming_budget_that_doesnt_hold(eb_agent_answers, over):
    """Guard: no zone, and nothing stops a deploy, as before."""
    service = await _service(first_seen=_ago(hours=1))
    await storage.save_slo_budget(_held_budget((await _slo(service)).id, **over))

    output = await _deploy_tool(service)

    assert (output.can_deploy, output.zone, output.budget_remaining) == (True, None, None)
    assert output.reason == NO_ZONE_REASON
    assert output.to_synthesis().evidence == [f"Nothing stops a deploy of {service}, but: {NO_ZONE_REASON}."]


async def test_the_deploy_tool_keeps_its_answer_past_the_first_day_with_a_critical_alert(eb_agent_answers):
    """Guard: past its first day, a budget with 90% left and a critical alert firing is green, as before."""
    service = await _service(first_seen=_ago(days=3))
    await storage.save_slo_budget(_held_budget((await _slo(service)).id, 0.9, warming_up=False, warming_up_until=None))

    output = await _deploy_tool(service)

    assert (output.can_deploy, output.zone, output.budget_remaining) == (True, "green", 0.9)
    assert output.to_synthesis().evidence[0].startswith(
        f"Deploy is safe for {service}. Error budget is healthy with 90% remaining"
    )


async def test_the_deploy_tool_keeps_a_freezes_answer_for_a_held_service_with_no_zone(eb_agent_answers):
    """Guard: frozen, with only a budget still warming up, which holds: the freeze's answer, as before."""
    service = await _service(first_seen=_ago(hours=1))
    await storage.save_slo_budget(_held_budget((await _slo(service)).id))
    await storage.start_deploy_freeze(service, reason="release train", started_by="alice")

    output = await _deploy_tool(service)

    assert (output.can_deploy, output.zone, output.budget_remaining) == (False, None, None)
    assert output.to_synthesis().evidence == [
        f"Deploy is blocked for {service} because Deployment freeze started by alice: release train."
    ]


def test_warming_budgets_set_no_service_zone():
    mature, new = (
        SloDefinition(id=i, name=i, service_name=s, slo_type=SloType.AVAILABILITY, target=0.99)
        for i, s in (("m", "steady"), ("n", "newcomer"))
    )
    budgets = {
        "m": SloBudget(slo_id="m", budget_remaining=0.6, burn_rate=0.5),
        "n": SloBudget(slo_id="n", budget_remaining=0.05, burn_rate=3.0, warming_up=True),
    }

    assert set(summarize([mature, new], budgets)) == {"steady"}
    assert warming_up_services([mature, new], budgets) == {"newcomer"}


# --- storage and API ----------------------------------------------------------------------------


async def test_warming_up_is_saved_and_served(client):
    slo = await _slo(await _service(first_seen=_ago(hours=1)))
    await storage.save_slo_budget(SloBudget(slo_id=slo.id, budget_remaining=0.3, burn_rate=0.7, warming_up=True))

    assert (await storage.get_slo_budget(slo.id)).warming_up
    rows = (await client.get("/api/slos")).json()["data"]
    assert next(r for r in rows if r["id"] == slo.id)["budget_warming_up"] is True
    assert (await client.get(f"/api/slos/{slo.id}/budget")).json()["data"]["budget"]["warming_up"] is True
