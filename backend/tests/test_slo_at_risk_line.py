"""An SLO is at risk where the Error Budget agent's zone turns orange: one ladder for both.

    budget left ──▶ the agent's lines (its params, a service's own) ──┬──▶ the agent's zone
                                                                      └──▶ the SLO's status
    at or under the yellow line (25% by default): orange or red, and at_risk (breached once spent)

Before, the status turned at_risk under 20% left while the agent's zone turned orange at 25%: with 22%
left the SLO read healthy and the agent said "deploy fixes only".
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations

from agenttel_server.agents.error_budget.agent import ErrorBudgetAgent
from agenttel_server.agents.registry import agent_registry
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentConfig
from agenttel_server.models.service import Service
from agenttel_server.models.slo import SloBudget, SloDefinition, SloType
from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.platform.slo.measure import measure_slos
from agenttel_server.platform.slo.status import slo_status
from agenttel_server.platform.storage.postgres import _PG_SCHEMA
from tests.sli_traffic import OPERATION, write_traffic

AGENT = "error-budget-agent"
# 1,000,000 requests at 99.9% allow 1000 bad ones: each one left out is 0.1% of the budget.
REQUESTS = 1_000_000
AT_RISK_OR_WORSE = ("at_risk", "breached")
ORANGE_OR_RED = ("orange", "red")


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


async def _slo(store, *, bad: float | None) -> SloDefinition:
    """A 99.9% availability SLO on a service of its own, with ``bad`` failed requests of REQUESTS four
    days ago (none in the last 72 h, so no burn alert can fire), or no requests at all with None."""
    service = f"svc-{uuid.uuid4().hex[:8]}"
    await storage.save_service(Service(name=service, first_seen=_ago(days=30), last_seen=_ago(minutes=1)))
    slo = SloDefinition(
        id=str(uuid.uuid4()), name=f"{service}-availability", service_name=service,
        operation_name=OPERATION, slo_type=SloType.AVAILABILITY, target=0.999,
    )
    await storage.save_slo(slo)
    if bad is not None:
        await write_traffic(store, service, OPERATION, requests=REQUESTS, errors=bad, at=_ago(days=4))
    return slo


async def _measured(*slos: SloDefinition) -> dict[str, SloBudget]:
    return {slo_id: status.budget for slo_id, status in (await measure_slos(get_tenant_id(), list(slos))).items()}


async def _agent_params(agent, params: dict) -> None:
    """The agent's params as a person saves them: in storage, and in the agent's own copy."""
    config = AgentConfig(params=params)
    await storage.save_agent_settings(get_tenant_id(), AGENT, config, "test")
    agent.config = config


# --- the rule ---------------------------------------------------------------------------------


@pytest.mark.parametrize(("left", "status"), [(0.25, "at_risk"), (0.2501, "healthy"), (0.251, "healthy"), (0.22, "at_risk")])
def test_at_risk_at_the_default_line_and_not_above_it(left, status):
    assert slo_status(SloBudget(slo_id="s", budget_remaining=left, burn_rate=0.5)) == status


@pytest.mark.parametrize(("line", "left", "status"), [
    (0.4, 0.4, "at_risk"), (0.4, 0.401, "healthy"), (0.1, 0.25, "healthy"), (0.1, 0.1, "at_risk"),
])
def test_a_budget_is_at_risk_at_its_own_line(line, left, status):
    assert slo_status(SloBudget(slo_id="s", budget_remaining=left, burn_rate=0.5, at_risk_line=line)) == status


def test_no_requests_is_never_at_risk_whatever_the_line():
    for line in (0.25, 1.0):
        for left in (0.0, 0.1, 1.0):
            budget = SloBudget(slo_id="s", budget_remaining=left, burn_rate=None, has_data=False, at_risk_line=line)
            assert slo_status(budget) == "no_data"


# --- measured ---------------------------------------------------------------------------------


async def test_measured_at_25_0_percent_left_it_is_at_risk_and_at_25_1_it_is_not(memory_telemetry_store):
    at_line = await _slo(memory_telemetry_store, bad=750)
    above = await _slo(memory_telemetry_store, bad=749)

    budgets = await _measured(at_line, above)

    assert (budgets[at_line.id].budget_remaining, budgets[above.id].budget_remaining) == (0.25, 0.251)
    assert (budgets[at_line.id].status, budgets[at_line.id].status_reason) == ("at_risk", "low_budget")
    assert (budgets[above.id].status, budgets[above.id].status_reason) == ("healthy", "within_target")
    assert budgets[at_line.id].at_risk_line == budgets[above.id].at_risk_line == 0.25
    assert budgets[at_line.id].firing_alert is None


async def test_a_services_own_line_moves_its_slo_and_no_other(eb_agent, memory_telemetry_store):
    """35% left on two services, one with its own lines (PUT .../thresholds keeps them in the agent's memory)."""
    own = await _slo(memory_telemetry_store, bad=650)
    other = await _slo(memory_telemetry_store, bad=650)
    await eb_agent.memory.set(f"zone_thresholds_{own.service_name}", {"green": 0.6, "yellow": 0.4, "orange": 0.2})

    budgets = await _measured(own, other)

    assert (budgets[own.id].status, budgets[own.id].at_risk_line) == ("at_risk", 0.4)
    assert (budgets[other.id].status, budgets[other.id].at_risk_line) == ("healthy", 0.25)
    assert eb_agent._classify_zone(0.35, service=own.service_name) == "orange"
    assert eb_agent._classify_zone(0.35, service=other.service_name) == "yellow"


async def test_the_agents_own_params_move_every_services_line(eb_agent, memory_telemetry_store):
    """A yellow line of 30%, saved as the agent's settings do (a numeric string reads as the number)."""
    slo = await _slo(memory_telemetry_store, bad=720)
    await _agent_params(eb_agent, {"zone_yellow_threshold": "0.3"})

    budget = (await _measured(slo))[slo.id]

    assert (budget.budget_remaining, budget.status, budget.at_risk_line) == (0.28, "at_risk", 0.3)
    assert eb_agent._classify_zone(0.28, service=slo.service_name) == "orange"


async def test_the_line_is_saved_and_served_with_the_budget(client, eb_agent, memory_telemetry_store):
    """Its own line set through the API, measured, saved, and read back by the SLO page's request."""
    slo = await _slo(memory_telemetry_store, bad=650)
    put = await client.put(f"/api/error-budget/services/{slo.service_name}/thresholds", json={"yellow": 0.4})
    assert put.status_code == 200

    await storage.save_slo_budget((await _measured(slo))[slo.id])

    saved = await storage.get_slo_budget(slo.id)
    assert (saved.status, saved.at_risk_line) == ("at_risk", 0.4)
    budget = (await client.get(f"/api/slos/{slo.id}/budget")).json()["data"]["budget"]
    assert (budget["status"], budget["at_risk_line"], budget["budget_remaining"]) == ("at_risk", 0.4, 0.35)


async def test_another_tenants_lines_move_nothing_here(eb_agent, memory_telemetry_store):
    here = get_tenant_id()
    slo = await _slo(memory_telemetry_store, bad=650)
    set_tenant_id(f"test_{uuid.uuid4().hex[:8]}")
    try:
        await eb_agent.memory.set(f"zone_thresholds_{slo.service_name}", {"green": 0.9, "yellow": 0.6, "orange": 0.45})
        await _agent_params(eb_agent, {"zone_yellow_threshold": 0.5})
    finally:
        set_tenant_id(here)

    budget = (await _measured(slo))[slo.id]

    assert (budget.status, budget.at_risk_line) == ("healthy", 0.25)
    assert eb_agent._classify_zone(0.35, service=slo.service_name) == "yellow"


async def test_no_requests_is_never_at_risk_even_on_a_line_of_100_percent(eb_agent, memory_telemetry_store):
    slo = await _slo(memory_telemetry_store, bad=None)
    await eb_agent.memory.set(f"zone_thresholds_{slo.service_name}", {"green": 1.0, "yellow": 1.0, "orange": 1.0})

    budget = (await _measured(slo))[slo.id]

    assert (budget.has_data, budget.status, budget.status_reason) == (False, "no_data", "no_requests")


# --- status and zone agree --------------------------------------------------------------------


LINE_SETS = {
    "defaults": ({}, None),
    "the agent's params": ({"zone_green_threshold": 0.7, "zone_yellow_threshold": 0.35, "zone_orange_threshold": 0.15}, None),
    "a service's own": ({}, {"green": 0.6, "yellow": 0.4, "orange": 0.2}),
    "a service's own over params": ({"zone_yellow_threshold": 0.3}, {"green": 0.9, "yellow": 0.6, "orange": 0.45}),
    "a service's own, one line": ({"zone_yellow_threshold": 0.3}, {"orange": 0.05}),
}


@pytest.mark.parametrize("lines", LINE_SETS.values(), ids=LINE_SETS.keys())
async def test_status_and_zone_agree_at_every_tenth_of_a_percent(eb_agent, memory_telemetry_store, lines):
    """From 0% to 100% left: at_risk (or breached) exactly where the agent's zone is orange or red, on the
    line the platform measured with."""
    params, own = lines
    slo = await _slo(memory_telemetry_store, bad=0)
    if params:
        await _agent_params(eb_agent, params)
    if own:
        await eb_agent.memory.set(f"zone_thresholds_{slo.service_name}", own)
    measured = (await _measured(slo))[slo.id]
    assert measured.status == "healthy"

    disagree = []
    for tenth in range(1001):
        left = tenth / 1000
        status = slo_status(measured.model_copy(update={"budget_remaining": left}))
        zone = eb_agent._classify_zone(left, service=slo.service_name)
        if (status in AT_RISK_OR_WORSE) != (zone in ORANGE_OR_RED):
            disagree.append((left, status, zone))
    assert disagree == []


# --- storage ----------------------------------------------------------------------------------
# Each in a schema of its own on a raw connection, in a transaction rolled back: nothing shared is touched.

VERSIONS = Path(__file__).resolve().parents[1] / "alembic" / "versions"


def _sql(pattern: str, step: str) -> list[str]:
    """The statements a migration's upgrade or downgrade runs, rendered for PostgreSQL."""
    (path,) = VERSIONS.glob(pattern)
    spec = importlib.util.spec_from_file_location(f"revision_{uuid.uuid4().hex}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    out = io.StringIO()
    context = MigrationContext.configure(dialect_name="postgresql", opts={"as_sql": True, "output_buffer": out})
    with Operations.context(context):
        getattr(module, step)()
    return [s.strip() for s in out.getvalue().split(";\n") if s.strip()]


@contextlib.asynccontextmanager
async def _scratch_schema(pg) -> AsyncIterator:
    async with pg._pool.acquire() as conn:
        transaction = conn.transaction()
        await transaction.start()
        try:
            name = f"scratch_{uuid.uuid4().hex[:10]}"
            await conn.execute(f'CREATE SCHEMA "{name}"')
            await conn.execute(f'SET LOCAL search_path TO "{name}"')
            yield conn, name
        finally:
            await transaction.rollback()


async def _line_column(conn, schema: str) -> tuple | None:
    row = await conn.fetchrow(
        """SELECT data_type, is_nullable, column_default FROM information_schema.columns
           WHERE table_schema = $1 AND table_name = 'slo_budgets' AND column_name = 'at_risk_line'""",
        schema,
    )
    return tuple(row) if row else None


async def test_the_revision_and_the_bootstrap_add_the_same_column(_pg_storage):
    async with _scratch_schema(_pg_storage) as (conn, schema):
        await conn.execute(_PG_SCHEMA)
        bootstrap = await _line_column(conn, schema)
        assert bootstrap == ("double precision", "YES", None)

        for statement in _sql("019_*.py", "downgrade"):
            await conn.execute(statement)
        assert await _line_column(conn, schema) is None
        for statement in _sql("019_*.py", "upgrade"):
            await conn.execute(statement)
        assert await _line_column(conn, schema) == bootstrap


async def test_a_budget_saved_without_a_status_is_at_risk_at_25_percent_left(_pg_storage):
    """The bootstrap gives a row saved before statuses existed the rule's status, at the default line."""
    async with _scratch_schema(_pg_storage) as (conn, _schema):
        await conn.execute(_PG_SCHEMA)
        for slo_id, left in (("at", 0.25), ("above", 0.251)):
            await conn.execute(
                "INSERT INTO slos (id, name, service_name, slo_type, target) VALUES ($1, $1, 'svc', 'availability', 0.999)",
                slo_id,
            )
            await conn.execute(
                "INSERT INTO slo_budgets (slo_id, budget_remaining, burn_rate, computed_at) VALUES ($1, $2, 0.5, 'then')",
                slo_id, left,
            )

        await conn.execute(_PG_SCHEMA)

        rows = await conn.fetch("SELECT slo_id, status FROM slo_budgets ORDER BY slo_id")
        assert {r["slo_id"]: r["status"] for r in rows} == {"above": "healthy", "at": "at_risk"}
