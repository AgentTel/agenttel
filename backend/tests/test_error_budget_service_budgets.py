"""Service budgets for the Error Budget agent and pages (EB pass).

    measured SLO budgets ──▶ summarize ──▶ zones, insights (0-100 %), forecast, what-if
    SLI series ──▶ service_burn_history (5 min) ──▶ trends, deploy/incident correlation
    deploy_freezes ──▶ freeze history (the agent's and people's)
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents.error_budget import ErrorBudgetAgent
from agenttel_server.agents.error_budget.attribution import (
    correlate_burn_with_deploys,
    correlate_burn_with_incidents,
)
from agenttel_server.agents.error_budget.service_budgets import service_burn_history, summarize
from agenttel_server.agents.registry import agent_registry
from agenttel_server.api.agents import _error_budget_agent_insights
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentConfig, AgentStatus
from agenttel_server.models.events import AgentEvent, EventType
from agenttel_server.models.slo import SloBudget, SloType
from agenttel_server.platform.context import get_tenant_id
from tests.sli_traffic import OPERATION, SERVICE, save_slo, write_traffic


@pytest.fixture
def eb_agent():
    agent = ErrorBudgetAgent()
    registered_here = agent_registry.get(agent.id) is None
    if registered_here:
        agent_registry.register(agent)
    yield agent_registry.get(agent.id)
    if registered_here:
        agent_registry.unregister(agent.id)


def _ago(**delta) -> datetime:
    return datetime.now(timezone.utc) - timedelta(**delta)


async def test_the_tightest_slo_sets_a_services_budget():
    loose = await save_slo(SloType.AVAILABILITY, 0.99)
    tight = await save_slo(SloType.LATENCY, 200.0)
    silent = await save_slo(SloType.AVAILABILITY, 0.999, service="quiet")
    budgets = {
        loose.id: SloBudget(slo_id=loose.id, budget_remaining=0.8, burn_rate=0.5),
        tight.id: SloBudget(slo_id=tight.id, budget_remaining=0.3, burn_rate=1.4),
        silent.id: SloBudget(slo_id=silent.id, budget_remaining=1.0, burn_rate=0.0, has_data=False),
    }

    services = summarize([loose, tight, silent], budgets)

    assert set(services) == {SERVICE}  # a silent service has no budget, not a full one
    sb = services[SERVICE]
    assert (sb.min_budget_remaining, sb.avg_budget_remaining) == (0.3, 0.55)
    assert (sb.tightest_slo_id, sb.tightest_burn_rate, sb.max_burn_rate) == (tight.id, 1.4, 1.4)


async def test_a_service_is_measured_from_its_shortest_history():
    whole = await save_slo(SloType.AVAILABILITY, 0.99)
    week, two_days = await save_slo(SloType.AVAILABILITY, 0.999), await save_slo(SloType.AVAILABILITY, 0.9)
    budgets = {
        whole.id: SloBudget(slo_id=whole.id, budget_remaining=0.9, burn_rate=0.2),
        week.id: SloBudget(slo_id=week.id, budget_remaining=0.5, burn_rate=0.8, covered_from=_ago(days=7)),
        two_days.id: SloBudget(slo_id=two_days.id, budget_remaining=0.7, burn_rate=0.4, covered_from=_ago(days=2)),
    }

    sb = summarize([whole, week, two_days], budgets)[SERVICE]

    assert sb.covered_from == budgets[two_days.id].covered_from
    assert summarize([whole], budgets)[SERVICE].covered_from is None


async def test_burn_history_is_every_five_minutes_with_the_hours_budget(memory_telemetry_store):
    slo = await save_slo(SloType.AVAILABILITY, 0.999)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=1, at=_ago(minutes=50))
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=3, at=_ago(minutes=12))

    [points] = (await service_burn_history(get_tenant_id(), [slo], datetime.now(timezone.utc))).values()

    assert [p["burn_rate"] for p in points] == [pytest.approx(1.0), pytest.approx(3.0)]
    assert all(p["budget_remaining"] is not None for p in points)


async def test_insights_report_percentages_trends_and_every_freeze(eb_agent, memory_telemetry_store):
    slo = await save_slo(SloType.AVAILABILITY, 0.999)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=2, at=_ago(minutes=20))
    since = _ago(days=7)
    await storage.save_slo_budget(SloBudget(slo_id=slo.id, budget_remaining=0.25, burn_rate=2.0, covered_from=since))
    await storage.start_deploy_freeze(SERVICE, reason="budget exhausted", started_by="error-budget-agent")
    await storage.lift_deploy_freeze(SERVICE, lifted_by="u-ops")
    await storage.start_deploy_freeze(SERVICE, reason="release train", started_by="u-ops")

    data = await _error_budget_agent_insights(eb_agent)

    [sb] = data["service_budgets"]
    assert sb["min_budget_remaining"] == 25.0 and sb["is_frozen"] is True
    assert datetime.fromisoformat(sb["covered_from"]) == since
    [trend] = data["burn_rate_trends"][SERVICE]
    assert trend["burn_rate"] == pytest.approx(2.0)
    assert 0 <= trend["budget_remaining"] <= 100
    events = [(e["action"], e["event"], e["by"]) for e in data["freeze_history"][SERVICE]]
    assert events == [
        ("freeze", "freeze_enforced", "error-budget-agent"),
        ("lift", "freeze_lifted", "u-ops"),
        ("freeze", "manual_freeze", "u-ops"),
    ]


async def test_the_agent_reads_burn_history_from_the_sli_series(memory_telemetry_store):
    from tests.sli_traffic import seed_operation

    await seed_operation()
    await save_slo(SloType.AVAILABILITY, 0.999)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=5, at=_ago(minutes=3))
    agent = ErrorBudgetAgent()

    observations = await agent.observe()

    [point] = observations["burn_history"][SERVICE]
    assert point["burn_rate"] == pytest.approx(5.0)
    assert agent.memory.get(f"burn_rate_history_{SERVICE}") is None  # no longer kept in memory


async def test_a_deploy_that_raised_the_burn_is_correlated(memory_telemetry_store):
    """Deploy 30 minutes ago: clean before it, 2 % errors after."""
    from tests.sli_traffic import seed_operation

    await seed_operation()
    await save_slo(SloType.AVAILABILITY, 0.999)
    for minutes in range(57, 32, -5):
        await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, at=_ago(minutes=minutes))
    for minutes in range(27, 1, -5):
        await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=20, at=_ago(minutes=minutes))
    agent = ErrorBudgetAgent()
    await agent.memory.set("deploy_events", [{"service": SERVICE, "version": "2.0", "deployed_at": _ago(minutes=30).isoformat()}])

    analysis = await agent.reason(await agent.observe())

    [correlation] = analysis["deploy_correlations"]
    assert correlation["burn_rate_after"] > correlation["burn_rate_before"]
    assert correlation["is_likely_cause"] is True


# --- a deploy's warning names the SLO whose burn it moved ---

OTHER_OPERATION = "GET /cart"
FIVE_MINUTES = timedelta(minutes=5)


def _deployed_at() -> datetime:
    """A deploy on a 5-minute bucket's start, half an hour or more ago, so each bucket is wholly before or after it."""
    from agenttel_server.platform.telemetry_store.series import floor_to

    return floor_to(_ago(minutes=30), FIVE_MINUTES)


async def _burns(store, operation: str, deployed: datetime, before: list[float], after: list[float], requests=1000) -> None:
    """``operation``'s errors in each 5-minute bucket: ``before`` the deploy, oldest first, ending just before it;
    ``after`` it, from its bucket on."""
    for k, errors in enumerate(before):
        at = deployed - FIVE_MINUTES * (len(before) - k) + timedelta(minutes=1)
        await write_traffic(store, SERVICE, operation, requests=requests, errors=errors, at=at)
    for k, errors in enumerate(after):
        await write_traffic(store, SERVICE, operation, requests=requests, errors=errors, at=deployed + FIVE_MINUTES * k + timedelta(minutes=1))


async def _two_slos(store, moved_first: bool):
    """Checkout availability on two operations, made in either order, with a long clean history, so every budget
    stays green (no freeze, no zone warning)."""
    from tests.sli_traffic import seed_operation

    for operation in (OPERATION, OTHER_OPERATION):
        await seed_operation(SERVICE, operation)
        await write_traffic(store, SERVICE, operation, requests=1e7, at=_ago(days=3))
    first, second = (OPERATION, OTHER_OPERATION) if moved_first else (OTHER_OPERATION, OPERATION)
    made = {first: await save_slo(SloType.AVAILABILITY, 0.999, operation=first)}
    made[second] = await save_slo(SloType.AVAILABILITY, 0.999, operation=second)
    return made[OPERATION], made[OTHER_OPERATION]


async def _deploy_warning(agent):
    """The one budget warning about the deploy that one cycle's reason() and decide() give."""
    actions = await agent.decide(await agent.reason(await agent.observe()))
    [warning] = [a for a in actions if a.action_type == "budget_warning" and "deploy_correlation" in a.params]
    return warning


async def _with_a_deploy(deployed: datetime) -> ErrorBudgetAgent:
    agent = ErrorBudgetAgent()
    await agent.memory.set("deploy_events", [{"service": SERVICE, "version": "2.0", "deployed_at": deployed.isoformat()}])
    return agent


@pytest.mark.parametrize("moved_first", [True, False], ids=["moved-first", "moved-second"])
async def test_a_deploys_warning_names_the_slo_whose_burn_it_moved_with_its_own_numbers(moved_first, memory_telemetry_store):
    """Two SLOs on two operations of checkout. POST /pay is clean until the deploy, then fails 2% (burn 20); GET /cart
    fails 0.5% (burn 5) throughout. The service's burn, its fastest SLO's, goes from 5 to 20, so the deploy looks
    like the cause; POST /pay's own goes from 0 to 20. The warning names POST /pay's SLO, with its numbers, not the
    service's (5 to 20, a 15x rise at 100%). Its budget is the service's least left, as before."""
    moved, other = await _two_slos(memory_telemetry_store, moved_first)
    deployed = _deployed_at()
    await _burns(memory_telemetry_store, OPERATION, deployed, [0] * 6, [20] * 6)
    await _burns(memory_telemetry_store, OTHER_OPERATION, deployed, [5] * 6, [5] * 6)

    warning = await _deploy_warning(await _with_a_deploy(deployed))

    assert warning.params.get("slo_id") == moved.id
    assert warning.params["burn_rate"] == pytest.approx(20.0)
    assert warning.description == f"Deploy {SERVICE} v2.0 correlated with burn rate increase of 20.00x (confidence: 50%)"
    assert warning.params["reasoning"].endswith("Deploy correlation: burn rate went from 0.0000 to 20.0000 after deploy")
    correlation = warning.params["deploy_correlation"]
    assert (correlation["slo_id"], correlation["burn_rate_before"], correlation["burn_rate_change"]) == (moved.id, 0.0, 20.0)
    assert warning.params["zone"] == "green" and warning.params["budget_remaining"] > 0.9


async def test_a_deploys_warning_is_listed_on_its_slos_drill_down_alone_and_sent_once(client, memory_telemetry_store):
    """After full cycles, GET /api/audit filtered by SLO lists the deploy's one warning on the SLO whose burn it
    moved, and not on the other SLO of the service. A second cycle sends nothing more."""
    from tests.test_freeze_request_closing import _cycle

    moved, other = await _two_slos(memory_telemetry_store, True)
    deployed = _deployed_at()
    await _burns(memory_telemetry_store, OPERATION, deployed, [0] * 6, [20] * 6)
    await _burns(memory_telemetry_store, OTHER_OPERATION, deployed, [5] * 6, [5] * 6)
    agent = await _with_a_deploy(deployed)
    agent.status = AgentStatus.RUNNING
    agent.config = AgentConfig(policy="auto-approve")

    await _cycle(agent)
    await _cycle(agent)

    def deploy_rows(entries):
        return [e["id"] for e in entries if "deploy_correlation" in (e.get("input_data") or {})]

    every = (await client.get(f"/api/audit?service={SERVICE}&action=budget_warning")).json()["data"]
    [row] = deploy_rows(every)
    on_moved = (await client.get(f"/api/audit?service={SERVICE}&slo={moved.id}&action=budget_warning")).json()["data"]
    on_other = (await client.get(f"/api/audit?service={SERVICE}&slo={other.id}&action=budget_warning")).json()["data"]
    assert (deploy_rows(on_moved), deploy_rows(on_other)) == ([row], [])


async def test_a_deploy_that_moved_both_slos_warns_once_naming_the_one_burning_faster(memory_telemetry_store):
    """POST /pay goes from 0 to 20 and GET /cart from 0 to 10: one warning, naming POST /pay's SLO, the higher burn
    after the deploy, whichever was made first."""
    moved, other = await _two_slos(memory_telemetry_store, False)
    deployed = _deployed_at()
    await _burns(memory_telemetry_store, OPERATION, deployed, [0] * 6, [20] * 6)
    await _burns(memory_telemetry_store, OTHER_OPERATION, deployed, [0] * 6, [10] * 6)

    warning = await _deploy_warning(await _with_a_deploy(deployed))

    assert warning.params.get("slo_id") == moved.id
    assert warning.params["burn_rate"] == pytest.approx(20.0)


async def test_a_deploy_no_single_slo_moved_enough_still_warns_naming_none(memory_telemetry_store):
    """Each operation fails in two buckets after the deploy, POST /pay in the first two and GET /cart in the next
    two, 2 of 100 requests each time: the service's burn rises on 8 bad requests, but neither SLO's on its own 4
    is a real signal. The warning still goes out, as the service's answer, names no SLO, and keeps the service's
    numbers: from 0 to 13.33 (four buckets at 20, two at 0)."""
    await _two_slos(memory_telemetry_store, True)
    deployed = _deployed_at()
    await _burns(memory_telemetry_store, OPERATION, deployed, [0] * 6, [2, 2, 0, 0, 0, 0], requests=100)
    await _burns(memory_telemetry_store, OTHER_OPERATION, deployed, [0] * 6, [0, 0, 2, 2, 0, 0], requests=100)

    warning = await _deploy_warning(await _with_a_deploy(deployed))

    assert "slo_id" not in warning.params and "slo_id" not in warning.params["deploy_correlation"]
    assert warning.params["burn_rate"] == pytest.approx(13.3333)


async def test_the_llm_is_shown_the_services_deploy_correlation_naming_no_slo(memory_telemetry_store, monkeypatch):
    """Every service green, one deploy: the LLM is asked about the correlation, and what it's shown is the service's,
    as before: no SLO named, the service's numbers (5 to 20), not POST /pay's own (0 to 20)."""
    from unittest.mock import AsyncMock

    from agenttel_server.agents.error_budget import agent as agent_module
    from agenttel_server.llm.base import LLMResponse

    llm = AsyncMock()
    llm.analyze = AsyncMock(return_value=LLMResponse(content="{}", model="m", usage={"input_tokens": 1, "output_tokens": 1}))
    monkeypatch.setattr(agent_module, "get_provider_for_scope", lambda *_a, **_k: llm)
    await _two_slos(memory_telemetry_store, True)
    deployed = _deployed_at()
    await _burns(memory_telemetry_store, OPERATION, deployed, [0] * 6, [20] * 6)
    await _burns(memory_telemetry_store, OTHER_OPERATION, deployed, [5] * 6, [5] * 6)
    agent = await _with_a_deploy(deployed)

    await agent.reason(await agent.observe())

    shown = llm.analyze.await_args.kwargs["data"]
    assert shown["deploy_correlations"] == [{
        "deploy_service": SERVICE, "deploy_version": "2.0", "deployed_at": deployed.isoformat(),
        "burn_rate_before": 5.0, "burn_rate_after": 20.0, "burn_rate_change": 15.0, "is_likely_cause": True,
        "correlation_confidence": 1.0,
    }]


async def test_an_incident_event_is_correlated_at_its_own_time(memory_telemetry_store):
    """Incident 30 minutes ago, clean before it, 2 % errors after.

    An incident event can carry only the service and severity: the event's
    time is when the incident started. Without it the agent subtracted an hour from
    datetime.min and failed every cycle while the event stayed in its memory.
    """
    from tests.sli_traffic import seed_operation

    await seed_operation()
    await save_slo(SloType.AVAILABILITY, 0.999)
    for minutes in range(57, 32, -5):
        await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, at=_ago(minutes=minutes))
    for minutes in range(27, 1, -5):
        await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=20, at=_ago(minutes=minutes))
    agent = ErrorBudgetAgent()
    await agent._on_incident_created(AgentEvent(
        event_type=EventType.INCIDENT_CREATED, source_agent="responder-agent",
        data={"service": SERVICE, "severity": "high"}, timestamp=_ago(minutes=30),
    ))

    analysis = await agent.reason(await agent.observe())

    [correlation] = analysis["incident_correlations"]
    assert correlation["burn_rate_during"] > correlation["burn_rate_before"]
    assert correlation["is_primary_cause"] is True


def test_incidents_and_deploys_without_a_time_are_skipped():
    burns = [{"burn_rate": 2.0, "timestamp": _ago(minutes=5).isoformat()}]

    assert correlate_burn_with_incidents(burns, [{"service": SERVICE}, {"service": SERVICE, "detected_at": "soon"}]) == []
    assert correlate_burn_with_deploys(burns, [{"service": SERVICE, "timestamp": ""}, {"service": SERVICE}]) == []


def test_a_time_without_a_zone_is_utc():
    burns = [{"burn_rate": 2.0, "timestamp": _ago(minutes=5).isoformat()}]
    naive = _ago(minutes=10).replace(tzinfo=None).isoformat()

    [incident] = correlate_burn_with_incidents(burns, [{"service": SERVICE, "detected_at": naive}])
    [deploy] = correlate_burn_with_deploys(burns, [{"service": SERVICE, "deployed_at": naive}])

    assert incident["burn_rate_during"] == 2.0
    assert deploy["burn_rate_after"] == 2.0


async def test_unknown_slo_ids_dont_count(memory_telemetry_store):
    slo = await save_slo(SloType.AVAILABILITY, 0.999)
    assert summarize([slo], {str(uuid.uuid4()): SloBudget(slo_id="x", budget_remaining=0.1, burn_rate=9)}) == {}


async def test_insights_zones_use_a_services_own_thresholds(eb_agent, memory_telemetry_store):
    """The page shows the zone the agent acts on, per-service overrides included."""
    slo = await save_slo(SloType.AVAILABILITY, 0.999)
    await storage.save_slo_budget(SloBudget(slo_id=slo.id, budget_remaining=0.4, burn_rate=1.0))
    await eb_agent.memory.set(f"zone_thresholds_{SERVICE}", {"green": 0.9, "yellow": 0.6, "orange": 0.45})

    [sb] = (await _error_budget_agent_insights(eb_agent))["service_budgets"]

    assert sb["zone"] == eb_agent._classify_zone(0.4, service=SERVICE) == "red"
    assert sb["headline"] == f"Hold deploys to {SERVICE}"


@pytest.mark.parametrize(("remaining", "frozen", "headline"), [
    (0.9, False, "Safe to deploy checkout"),
    (0.4, False, "Deploy checkout with care"),
    (0.2, False, "Deploy fixes only to checkout"),
    (0.05, False, "Hold deploys to checkout"),
    (0.9, True, "Hold deploys to checkout"),  # a frozen service's answer is to hold, whatever its zone
])
async def test_insights_give_each_services_answer_to_can_i_deploy(eb_agent, memory_telemetry_store, remaining, frozen, headline):
    """What the agent's page and its card on Home headline the service with, made here, once (deploy_headline)."""
    slo = await save_slo(SloType.AVAILABILITY, 0.999)
    await storage.save_slo_budget(SloBudget(slo_id=slo.id, budget_remaining=remaining, burn_rate=1.0))
    if frozen:
        await storage.start_deploy_freeze(SERVICE, reason="release train", started_by="u-ops")

    [sb] = (await _error_budget_agent_insights(eb_agent))["service_budgets"]

    assert (sb["headline"], sb["is_frozen"]) == (headline, frozen)
