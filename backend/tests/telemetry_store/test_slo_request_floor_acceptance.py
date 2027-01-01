"""Fewer than 5 requests in an SLO's window is "No data", on every store and every path that reads the budget.

    3 requests, 1 failed ──▶ measure_slos: no_data, too_few_requests, no alert, no burn table
                         ──▶ saved ──▶ GET budget: null budget, status_reason too_few_requests
                                   ──▶ the SLO list: null budget, budget_status_reason too_few_requests
                         ──▶ the preview: null budget_remaining, too_few_requests
                         ──▶ an Error Budget agent cycle: no data, no zone, warning, freeze or approval
    5 requests, 1 failed ──▶ measured as before: at_risk, low_traffic (the floor is no stronger than 5)
    5 failed in the hour ──▶ the critical row still fires (a real outage at the floor)

Each case runs on memory, Postgres and ClickHouse. The key's first request is over a day before now, so a budget
that has data isn't warming up. Availability SLOs are at 99%. Every span is at least 20 minutes old but for the
last minutes of an outage, so a read at the wall clock (the API's) sees what the test's ``now`` sees.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

import pytest

from agenttel_server.agents.coordinator import coordinator
from agenttel_server.agents.error_budget import ErrorBudgetAgent
from agenttel_server.api.slos import _measure_and_save
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentConfig, AgentStatus
from agenttel_server.models.events import EventType
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import SloBudget, SloDefinition, SloType
from agenttel_server.platform.approval import approval_workflow
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.slo.measure import measure_slos
from tests.kit.stores import each_store  # noqa: F401 - a fixture
from tests.sli_traffic import write_traffic
from tests.telemetry_store.test_contract import (  # noqa: F401 - fixtures: a store's clock, late
    late_store_clock,
    store_clock,
)

OPERATION = "GET /exports/:id"
THRESHOLD_MS = 300.0
# What the Error Budget agent does on a zone: warn, freeze, or ask to move budget.
ZONE_ACTIONS = {"budget_warning", "enforce_deployment_freeze", "recommend_budget_reallocation"}


@pytest.fixture
def eb_agent(monkeypatch):
    """A running Error Budget agent on the heuristic path, registered so approvals run through it."""
    from agenttel_server.agents.registry import agent_registry

    def no_llm(*args, **kwargs):
        raise RuntimeError("no LLM in this test")

    monkeypatch.setattr("agenttel_server.agents.error_budget.agent.get_provider_for_scope", no_llm)
    previous = agent_registry.get("error-budget-agent")
    agent = ErrorBudgetAgent()
    agent.status = AgentStatus.RUNNING
    agent.config = AgentConfig(policy="require-approval")
    agent_registry.register(agent)
    yield agent
    agent_registry.unregister(agent.id)
    if previous is not None:
        agent_registry.register(previous)


async def _slo(
    now: datetime, *, slo_type: SloType = SloType.AVAILABILITY, window_days: int = 30,
) -> SloDefinition:
    """An SLO on a service and operation of its own, both discovered a month ago."""
    service = f"floor-{uuid.uuid4().hex[:8]}"
    await storage.save_service(Service(name=service, first_seen=now - timedelta(days=30), last_seen=now))
    await storage.save_operation(Operation(name=OPERATION, service_name=service, last_seen=now))
    slo = SloDefinition(
        id=str(uuid.uuid4()), name=f"{service}-{slo_type.value}", service_name=service, operation_name=OPERATION,
        slo_type=slo_type, target=THRESHOLD_MS if slo_type == SloType.LATENCY else 0.99, window_days=window_days,
    )
    await storage.save_slo(slo)
    return slo


async def _served(store, slo: SloDefinition, now: datetime, ago: timedelta, *, failed: bool = False,
                  requests: float = 1.0, latency_ms: float = 100.0) -> None:
    await write_traffic(store, slo.service_name, OPERATION, requests=requests, errors=requests if failed else 0,
                        latency_ms=latency_ms, at=now - ago)


async def _budget(slo: SloDefinition, now: datetime) -> tuple[SloBudget, list[dict]]:
    status = (await measure_slos(get_tenant_id(), [slo], now=now))[slo.id]
    return status.budget, status.alerts


def _is_too_few(budget: SloBudget, alerts: list[dict]) -> None:
    assert (budget.has_data, budget.status, budget.status_reason) == (False, "no_data", "too_few_requests")
    assert alerts == []
    assert budget.firing_alert is None
    assert budget.burn_windows is None
    assert budget.exhaustion_hours is None


# --- under the floor ---------------------------------------------------------------------------------------------


async def test_one_failed_request_in_three_is_no_data_on_every_path(each_store, late_store_clock, client, eb_agent):  # noqa: F811
    now = late_store_clock
    slo = await _slo(now)
    await _served(each_store, slo, now, timedelta(days=2))  # its first request
    await _served(each_store, slo, now, timedelta(hours=3))
    await _served(each_store, slo, now, timedelta(hours=2), failed=True)

    _is_too_few(*await _budget(slo, now))

    saved = await _measure_and_save(slo)
    assert (saved.has_data, saved.status_reason) == (False, "too_few_requests")
    got = (await client.get(f"/api/slos/{slo.id}/budget")).json()["data"]
    assert got["budget"] is None
    assert got["status_reason"] == "too_few_requests"

    listed = (await client.get("/api/slos", params={"service_name": slo.service_name})).json()["data"]
    [row] = [row for row in listed if row["id"] == slo.id]
    assert (row["budget_remaining"], row["budget_status"], row["budget_status_reason"]) == (
        None, "no_data", "too_few_requests",
    )

    preview = (await client.post("/api/slos/preview", json={
        "service_name": slo.service_name, "operation_name": OPERATION, "slo_type": "availability", "target": 0.99,
    })).json()["data"]
    assert (preview["has_data"], preview["budget_remaining"], preview["status_reason"]) == (
        False, None, "too_few_requests",
    )
    assert preview["firing_rows"] == []

    observed = await eb_agent.observe()
    assert slo.id in observed["no_data_slos"]
    actions = await eb_agent.run_cycle()
    assert [a.action_type for a in actions if a.action_type in ZONE_ACTIONS] == []
    assert [a for a in await approval_workflow.list_pending() if a.params.get("service") == slo.service_name] == []
    assert await storage.get_active_deploy_freeze(slo.service_name) is None
    zone_events = [
        e for e in coordinator.recent_events()
        if e.event_type == EventType.BUDGET_ZONE_CHANGED and e.data.get("service") == slo.service_name
    ]
    assert zone_events == []
    assert await storage.list_notifications(limit=None) == []


async def test_three_good_requests_are_no_data_not_a_full_budget(each_store, late_store_clock):  # noqa: F811
    now = late_store_clock
    slo = await _slo(now)
    for ago in (timedelta(days=2), timedelta(hours=3), timedelta(hours=1)):
        await _served(each_store, slo, now, ago)

    budget, alerts = await _budget(slo, now)

    _is_too_few(budget, alerts)
    assert budget.sli is None and budget.burn_rate is None


async def test_a_single_slow_request_is_not_a_latency_reading(each_store, late_store_clock):  # noqa: F811
    now = late_store_clock
    slo = await _slo(now, slo_type=SloType.LATENCY)
    await _served(each_store, slo, now, timedelta(days=2), latency_ms=THRESHOLD_MS * 3)

    budget, alerts = await _budget(slo, now)

    _is_too_few(budget, alerts)
    assert budget.sli is None and not budget.low_traffic


async def test_four_failed_of_four_is_no_data(each_store, late_store_clock):  # noqa: F811
    now = late_store_clock
    slo = await _slo(now)
    for ago in (timedelta(days=2), timedelta(hours=5), timedelta(hours=3), timedelta(hours=1)):
        await _served(each_store, slo, now, ago, failed=True)

    budget, alerts = await _budget(slo, now)

    _is_too_few(budget, alerts)
    assert budget.sli is None and not budget.low_traffic


async def test_a_one_day_slo_under_the_floor_raises_no_alert_from_older_failures(each_store, late_store_clock):  # noqa: F811
    """The 72 h / 6 h row reads 3 days of a 1-day SLO's traffic: 5 failed of 6 over 72 h, 2 of 3 over 6 h, both
    over its 1x. Its own window holds 3 requests, too few to measure, so nothing alerts on it."""
    now = late_store_clock
    slo = await _slo(now, window_days=1)
    await _served(each_store, slo, now, timedelta(days=4))  # its first request
    for ago in (timedelta(hours=59), timedelta(hours=45), timedelta(hours=31)):
        await _served(each_store, slo, now, ago, failed=True)
    await _served(each_store, slo, now, timedelta(hours=5), failed=True)
    await _served(each_store, slo, now, timedelta(hours=3))
    await _served(each_store, slo, now, timedelta(hours=1), failed=True)

    _is_too_few(*await _budget(slo, now))


# --- at the floor: as before -------------------------------------------------------------------------------------


async def test_five_requests_one_failed_measures_as_before(each_store, late_store_clock):  # noqa: F811
    now = late_store_clock
    slo = await _slo(now)
    for ago in (timedelta(days=2), timedelta(hours=4), timedelta(hours=3), timedelta(hours=2)):
        await _served(each_store, slo, now, ago)
    await _served(each_store, slo, now, timedelta(hours=1), failed=True)

    budget, alerts = await _budget(slo, now)

    assert (budget.has_data, budget.warming_up, budget.low_traffic) == (True, False, True)
    assert (budget.status, budget.status_reason) == ("at_risk", "low_traffic")
    assert (budget.total, budget.bad) == (5.0, 1.0)
    assert alerts == []


async def test_a_real_outage_still_fires_at_the_floor(each_store, late_store_clock):  # noqa: F811
    """5 failed requests in the last hour, 2 of them in the last 5 minutes, on a route with a thousand good
    requests two days ago: the critical row (1 h / 5 min, 14.4x) fires on exactly 5 and 2."""
    now = late_store_clock
    slo = await _slo(now)
    await _served(each_store, slo, now, timedelta(days=2), requests=1000.0)
    for ago in (timedelta(minutes=50), timedelta(minutes=40), timedelta(minutes=20),
                timedelta(minutes=4), timedelta(minutes=2)):
        await _served(each_store, slo, now, ago, failed=True)

    budget, alerts = await _budget(slo, now)

    assert budget.has_data and not budget.warming_up
    assert alerts and alerts[0]["severity"] == "critical"
    assert budget.firing_alert is not None and budget.firing_alert["severity"] == "critical"
    assert (budget.status, budget.status_reason) == ("at_risk", "alert_firing")
