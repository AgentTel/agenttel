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
import json
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

from agenttel_server.agents.error_budget.agent import ErrorBudgetAgent
from agenttel_server.agents.error_budget.policy import get_deployment_policy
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


def test_a_line_of_0_is_a_line():
    """A budget measured on a line of 0 turns at_risk only once spent (breached): not on the default line."""
    assert slo_status(SloBudget(slo_id="s", budget_remaining=0.1, burn_rate=0.5, at_risk_line=0.0)) == "healthy"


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


async def test_a_yellow_line_saved_over_the_green_one_turns_it_at_risk_where_the_zone_turns_orange(
    client, eb_agent, memory_telemetry_store,
):
    """{"yellow": 0.6} with green left at 50%, as PUT .../thresholds saved it before it checked the order:
    55% left is green to the agent, so healthy; 50% is orange, so at risk. The PUT now refuses those lines
    and leaves the saved ones as they are."""
    above = await _slo(memory_telemetry_store, bad=450)
    at = await _slo(memory_telemetry_store, bad=500)
    for slo in (above, at):
        await eb_agent.memory.set(f"zone_thresholds_{slo.service_name}", {"green": 0.5, "yellow": 0.6, "orange": 0.1})
    put = await client.put(f"/api/error-budget/services/{above.service_name}/thresholds", json={"yellow": 0.6})
    assert put.status_code == 422, put.text

    budgets = await _measured(above, at)

    assert (budgets[above.id].budget_remaining, budgets[above.id].status, budgets[above.id].at_risk_line) == (0.55, "healthy", 0.5)
    assert eb_agent._classify_zone(0.55, service=above.service_name) == "green"
    assert (budgets[at.id].budget_remaining, budgets[at.id].status, budgets[at.id].at_risk_line) == (0.5, "at_risk", 0.5)
    assert eb_agent._classify_zone(0.5, service=at.service_name) == "orange"


# --- the lines a person saves -----------------------------------------------------------------
# PUT .../thresholds saves a service's own lines only in order, 0 < orange < yellow < green < 1, so for
# every line set it saves the at-risk line is its yellow one.

ORDER_DETAIL = "Lines are fractions between 0 and 1, with green above yellow above orange."
GOOD_LINES = {"green": 0.6, "yellow": 0.4, "orange": 0.2}

# Each with the lines the 422 names as checked: as Python writes them, a line left out at its default
OUT_OF_ORDER = {
    # Every order of 10%, 25% and 50% but the one that is in order
    "yellow over green": ({"green": 0.25, "yellow": 0.5, "orange": 0.1}, "green 0.25, yellow 0.5, orange 0.1"),
    "orange over yellow": ({"green": 0.5, "yellow": 0.1, "orange": 0.25}, "green 0.5, yellow 0.1, orange 0.25"),
    "orange over green": ({"green": 0.25, "yellow": 0.1, "orange": 0.5}, "green 0.25, yellow 0.1, orange 0.5"),
    "orange over both, yellow over green": ({"green": 0.1, "yellow": 0.25, "orange": 0.5}, "green 0.1, yellow 0.25, orange 0.5"),
    "yellow over both, orange over green": ({"green": 0.1, "yellow": 0.5, "orange": 0.25}, "green 0.1, yellow 0.5, orange 0.25"),
    # Equal lines
    "green and yellow equal": ({"green": 0.4, "yellow": 0.4, "orange": 0.1}, "green 0.4, yellow 0.4, orange 0.1"),
    "yellow and orange equal": ({"green": 0.5, "yellow": 0.2, "orange": 0.2}, "green 0.5, yellow 0.2, orange 0.2"),
    "all three equal": ({"green": 0.3, "yellow": 0.3, "orange": 0.3}, "green 0.3, yellow 0.3, orange 0.3"),
    # 0 and 1
    "orange at 0": ({"green": 0.5, "yellow": 0.25, "orange": 0.0}, "green 0.5, yellow 0.25, orange 0.0"),
    "green at 1": ({"green": 1.0, "yellow": 0.25, "orange": 0.1}, "green 1.0, yellow 0.25, orange 0.1"),
    # Outside 0 to 1
    "orange under 0": ({"green": 0.5, "yellow": 0.25, "orange": -0.1}, "green 0.5, yellow 0.25, orange -0.1"),
    "green over 1": ({"green": 1.5, "yellow": 0.25, "orange": 0.1}, "green 1.5, yellow 0.25, orange 0.1"),
    "percents, not fractions": ({"green": 50, "yellow": 25, "orange": 10}, "green 50.0, yellow 25.0, orange 10.0"),
    "not a number": ({"green": float("nan"), "yellow": 0.25, "orange": 0.1}, "green nan, yellow 0.25, orange 0.1"),
    "infinite": ({"green": float("inf"), "yellow": 0.25, "orange": 0.1}, "green inf, yellow 0.25, orange 0.1"),
    # Lines to three places, named as checked
    "yellow over green, to three places": ({"green": 0.375, "yellow": 0.625, "orange": 0.125}, "green 0.375, yellow 0.625, orange 0.125"),
    # A line left out takes its default: 50% green under a 60% yellow, 10% orange
    "only yellow, over the default green": ({"yellow": 0.6}, "green 0.5, yellow 0.6, orange 0.1"),
    # The default yellow and orange over a 20% green
    "only green, under the default yellow": ({"green": 0.2}, "green 0.2, yellow 0.25, orange 0.1"),
    # The default yellow under a 30% orange
    "green and orange, orange over the default yellow": ({"green": 0.6, "orange": 0.3}, "green 0.6, yellow 0.25, orange 0.3"),
}


@pytest.mark.parametrize(("lines", "checked"), OUT_OF_ORDER.values(), ids=OUT_OF_ORDER.keys())
async def test_lines_out_of_order_are_a_422_naming_the_lines_it_checked_and_nothing_is_saved(client, eb_agent, lines, checked):
    service = f"svc-{uuid.uuid4().hex[:8]}"
    await eb_agent.memory.set(f"zone_thresholds_{service}", GOOD_LINES)

    # Sent as Python's json module writes them, so NaN and Infinity go as numbers, not as words
    resp = await client.put(
        f"/api/error-budget/services/{service}/thresholds", content=json.dumps(lines), headers={"content-type": "application/json"},
    )

    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == f"{ORDER_DETAIL} Got {checked}."
    assert eb_agent.memory.get(f"zone_thresholds_{service}") == GOOD_LINES
    assert await storage.load_agent_memory_prefix(AGENT, get_tenant_id(), f"zone_thresholds_{service}") == {
        f"zone_thresholds_{service}": GOOD_LINES,
    }


async def test_the_422_says_what_lines_must_be_and_names_the_lines_it_checked_a_line_left_out_at_its_default(client, eb_agent):
    resp = await client.put(f"/api/error-budget/services/svc-{uuid.uuid4().hex[:8]}/thresholds", json={"yellow": 0.6})

    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == (
        "Lines are fractions between 0 and 1, with green above yellow above orange. Got green 0.5, yellow 0.6, orange 0.1."
    )


# Values that aren't numbers keep FastAPI's own 422: its list of what failed, each naming the field
NOT_NUMBERS = {
    "a word": ({"green": "half", "yellow": 0.25, "orange": 0.1}, "green"),
    "null": ({"green": 0.5, "yellow": None, "orange": 0.1}, "yellow"),
    "a list": ({"green": 0.5, "yellow": 0.25, "orange": [0.1]}, "orange"),
    "true": ({"green": True, "yellow": 0.25, "orange": 0.1}, "green"),
    "false": ({"green": 0.5, "yellow": 0.25, "orange": False}, "orange"),
    "a number in a string": ({"green": "0.6", "yellow": 0.4, "orange": 0.2}, "green"),
}


@pytest.mark.parametrize(("lines", "field"), NOT_NUMBERS.values(), ids=NOT_NUMBERS.keys())
async def test_values_that_arent_numbers_keep_fastapis_own_422_and_nothing_is_saved(client, eb_agent, lines, field):
    service = f"svc-{uuid.uuid4().hex[:8]}"
    await eb_agent.memory.set(f"zone_thresholds_{service}", GOOD_LINES)

    resp = await client.put(f"/api/error-budget/services/{service}/thresholds", json=lines)

    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    assert isinstance(detail, list)
    assert [e["loc"] for e in detail] == [["body", field]]
    assert ORDER_DETAIL not in resp.text
    assert eb_agent.memory.get(f"zone_thresholds_{service}") == GOOD_LINES


async def test_the_routes_description_says_a_line_left_out_takes_its_default(client):
    schema = (await client.get("/openapi.json")).json()
    put = schema["paths"]["/api/error-budget/services/{service}/thresholds"]["put"]

    assert put["description"] == "A line left out takes its default: green 0.5, yellow 0.25, orange 0.1."
    # The defaults it names are the ones a line left out takes
    body = put["requestBody"]["content"]["application/json"]["schema"]["$ref"].rsplit("/", 1)[-1]
    assert {k: v["default"] for k, v in schema["components"]["schemas"][body]["properties"].items()} == {
        "green": 0.5, "yellow": 0.25, "orange": 0.1,
    }


@pytest.mark.parametrize("lines", [GOOD_LINES, {"green": 0.99, "yellow": 0.5, "orange": 0.01}, {}], ids=["in order", "near 0 and 1", "the defaults"])
async def test_lines_in_order_are_saved(client, eb_agent, lines):
    service = f"svc-{uuid.uuid4().hex[:8]}"
    saved = {"green": 0.5, "yellow": 0.25, "orange": 0.1, **lines}

    resp = await client.put(f"/api/error-budget/services/{service}/thresholds", json=lines)

    assert resp.status_code == 200, resp.text
    assert resp.json()["data"] == {"service": service, "thresholds": saved}
    assert eb_agent.memory.get(f"zone_thresholds_{service}") == saved
    assert await storage.load_agent_memory_prefix(AGENT, get_tenant_id(), f"zone_thresholds_{service}") == {
        f"zone_thresholds_{service}": saved,
    }


async def test_an_own_line_that_cant_be_read_still_measures_the_budget(eb_agent, memory_telemetry_store):
    """A null line, as imported memory can hold: the params' line stands in for it, for both."""
    slo = await _slo(memory_telemetry_store, bad=650)
    await eb_agent.memory.set(f"zone_thresholds_{slo.service_name}", {"green": 0.6, "yellow": None})

    budget = (await _measured(slo))[slo.id]

    assert (budget.budget_remaining, budget.status, budget.at_risk_line) == (0.35, "healthy", 0.25)
    assert eb_agent._classify_zone(0.35, service=slo.service_name) == "yellow"


async def test_a_changed_line_is_saved_over_the_last(eb_agent, memory_telemetry_store):
    """The budget's row is updated on each measurement: the line with it."""
    slo = await _slo(memory_telemetry_store, bad=650)
    await eb_agent.memory.set(f"zone_thresholds_{slo.service_name}", {"yellow": 0.4})
    await storage.save_slo_budget((await _measured(slo))[slo.id])
    assert (await storage.get_slo_budget(slo.id)).at_risk_line == 0.4

    await eb_agent.memory.set(f"zone_thresholds_{slo.service_name}", {"yellow": 0.3})
    await storage.save_slo_budget((await _measured(slo))[slo.id])

    saved = await storage.get_slo_budget(slo.id)
    assert (saved.status, saved.at_risk_line) == ("healthy", 0.3)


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
    # Yellow over green, as lines saved before PUT .../thresholds checked their order can be, and the
    # agent's params still can: the zone turns orange at the green line then, and so does the status.
    "a service's own yellow over its green": ({}, {"yellow": 0.6}),
    "the params' yellow over their green": ({"zone_yellow_threshold": 0.6}, None),
    "a service's own orange over its yellow": ({}, {"green": 0.6, "yellow": 0.3, "orange": 0.4}),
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


# --- the agent's answers read the same line ---------------------------------------------------
# 35% left on a service whose own yellow line is 40%: the SLO is at risk, so its zone is orange wherever
# the agent gives it (its tools, served through MCP and Ask Agent, and its insight).


async def _own_line_at_35(store, eb_agent) -> SloDefinition:
    slo = await _slo(store, bad=650)
    await eb_agent.memory.set(f"zone_thresholds_{slo.service_name}", {"green": 0.6, "yellow": 0.4, "orange": 0.2})
    budget = (await _measured(slo))[slo.id]
    assert (budget.budget_remaining, budget.status) == (0.35, "at_risk")
    await storage.save_slo_budget(budget)
    return slo


def _message(query: str, **params):
    from agenttel_server.agents.coordinator import AgentMessage

    return AgentMessage(from_agent="test", to_agent=AGENT, query=query, params=params)


async def test_check_deploy_safety_reads_the_services_own_line(eb_agent, memory_telemetry_store):
    slo = await _own_line_at_35(memory_telemetry_store, eb_agent)

    answer = await eb_agent.handle_message(_message("can_deploy", service=slo.service_name))

    assert (answer["zone"], answer["budget_remaining"]) == ("orange", 0.35)
    assert answer["policy"] == get_deployment_policy("orange")


async def test_get_budget_status_reads_the_services_own_line(eb_agent, memory_telemetry_store):
    slo = await _own_line_at_35(memory_telemetry_store, eb_agent)

    by_service = await eb_agent.handle_message(_message("budget_status", service=slo.service_name))
    by_slo = await eb_agent.handle_message(_message("budget_status", slo_id=slo.id))

    assert by_service["overall_zone"] == "orange"
    assert [b["zone"] for b in by_service["budgets"]] == ["orange"]
    assert by_slo["zone"] == "orange"


async def test_the_budget_report_reads_each_services_own_line(eb_agent, memory_telemetry_store):
    slo = await _own_line_at_35(memory_telemetry_store, eb_agent)

    report = await eb_agent.handle_message(_message("budget_report"))

    (service,) = [s for s in report["services"] if s["service"] == slo.service_name]
    assert service["zone"] == "orange"
    assert [e["zone"] for e in service["slos"]] == ["orange"]


async def _budget_warnings(client, service: str) -> list[dict]:
    insights = (await client.get("/api/agents/insights", params={"service": service})).json()["data"]
    return [i for i in insights if i.get("agent") == AGENT and i.get("type") == "budget_warning"]


@pytest.mark.parametrize(("bad", "severity"), [(750, "high"), (749, None), (900, "critical"), (899, "high")])
async def test_the_error_budget_insight_warns_from_the_line(client, eb_agent, memory_telemetry_store, bad, severity):
    """At 25.0% left (orange) it warns; at 25.1% (yellow) it doesn't; at 10.0% (red) it's critical."""
    slo = await _slo(memory_telemetry_store, bad=bad)
    await storage.save_slo_budget((await _measured(slo))[slo.id])

    warnings = await _budget_warnings(client, slo.service_name)

    assert [w["severity"] for w in warnings] == ([severity] if severity else [])


async def test_the_error_budget_insight_reads_the_services_own_line(client, eb_agent, memory_telemetry_store):
    slo = await _own_line_at_35(memory_telemetry_store, eb_agent)

    warnings = await _budget_warnings(client, slo.service_name)

    assert [w["severity"] for w in warnings] == ["high"]


async def test_the_slo_agents_count_of_budgets_at_risk_reads_the_line(eb_agent, memory_telemetry_store):
    from agenttel_server.agents.slo import SloAgent
    from agenttel_server.api.agents import _slo_agent_insights

    at = await _slo(memory_telemetry_store, bad=750)
    above = await _slo(memory_telemetry_store, bad=749)
    for budget in (await _measured(at, above)).values():
        await storage.save_slo_budget(budget)
    assert (await _slo_agent_insights(SloAgent()))["summary"]["budgets_at_risk"] == 1

    await _own_line_at_35(memory_telemetry_store, eb_agent)
    assert (await _slo_agent_insights(SloAgent()))["summary"]["budgets_at_risk"] == 2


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


def test_the_revision_follows_the_proposals_agent_target_and_leaves_one_head():
    """Revision 020 on 019, so `alembic upgrade head` has one head to go to."""
    (path,) = VERSIONS.glob("*_slo_budget_at_risk_line.py")
    assert path.name == "020_slo_budget_at_risk_line.py"
    text = path.read_text()
    assert 'revision: str = "020"' in text and 'down_revision: str | None = "019"' in text
    assert len(ScriptDirectory(str(VERSIONS.parent)).get_heads()) == 1


async def test_the_revision_and_the_bootstrap_add_the_same_column(_pg_storage):
    async with _scratch_schema(_pg_storage) as (conn, schema):
        await conn.execute(_PG_SCHEMA)
        bootstrap = await _line_column(conn, schema)
        assert bootstrap == ("double precision", "YES", None)

        for statement in _sql("020_*.py", "downgrade"):
            await conn.execute(statement)
        assert await _line_column(conn, schema) is None
        for statement in _sql("020_*.py", "upgrade"):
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


async def test_the_metadata_alembic_reads_has_the_column_as_the_bootstrap_does(_pg_storage):
    """platform/storage/schema.py keeps the line's column as the bootstrap makes it: a nullable double."""
    from agenttel_server.platform.storage.schema import slo_budgets

    async with _scratch_schema(_pg_storage) as (conn, schema):
        await conn.execute(_PG_SCHEMA)
        assert await _line_column(conn, schema) == ("double precision", "YES", None)

    column = slo_budgets.c.get("at_risk_line")
    assert column is not None
    assert (type(column.type).__name__, column.nullable, column.server_default) == ("Float", True, None)
