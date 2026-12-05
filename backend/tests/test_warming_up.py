"""Budgets warm up for their first 24 hours of history.

    history starts at the SLO's own first request, never before the store began: the point
    its covered_from has, not its service's first sighting
    under 24 h ──▶ SloBudget.warming_up ──▶ shown, but no zone, budget warning or freeze
    burn alerts don't wait for it: a row fires once its own long window is held

Before, a new install measured budgets over minutes of data: they swung (10 % → 25 % →
22 % → 32 % in five minutes), the zone flipped every minute, and the bell got a budget
warning a minute.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents.error_budget import ErrorBudgetAgent
from agenttel_server.agents.error_budget.service_budgets import summarize, warming_up_services
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentConfig, AgentStatus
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
