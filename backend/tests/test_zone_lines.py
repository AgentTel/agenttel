"""The Error Budget agent's zone lines, read from one place (platform/slo/zones.py).

    the agent's params ── zone_lines ──┬── the agent (_zone_thresholds, _classify_zone)
    a service's own lines ─────────────┘   measure_slos (zone_book, from storage): budget.at_risk_line

The agent read its lines itself, so the SLO status couldn't: they moved below both, the agent's
behaviour unchanged. An SLO turns at_risk at the yellow line (tests/test_slo_at_risk_line.py).
"""

from __future__ import annotations

import uuid

import pytest

from agenttel_server.agents.error_budget.agent import ErrorBudgetAgent
from agenttel_server.agents.error_budget.service_budgets import default_zone
from agenttel_server.agents.registry import agent_registry
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentConfig
from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.platform.slo.zones import (
    DEFAULT_LINES,
    ZoneBook,
    ZoneLines,
    override_key,
    zone_book,
    zone_lines,
)

AGENT = "error-budget-agent"


@pytest.fixture
def eb_agent():
    agent = ErrorBudgetAgent()
    registered_here = agent_registry.get(agent.id) is None
    if registered_here:
        agent_registry.register(agent)
    yield agent_registry.get(agent.id)
    if registered_here:
        agent_registry.unregister(agent.id)


@pytest.mark.parametrize(("left", "zone"), [
    (1.0, "green"), (0.51, "green"), (0.50, "yellow"), (0.26, "yellow"), (0.25, "orange"),
    (0.11, "orange"), (0.10, "red"), (0.0, "red"), (-0.5, "red"),
])
def test_a_line_is_the_zone_below_it(left, zone):
    assert ZoneLines(0.50, 0.25, 0.10) == DEFAULT_LINES
    assert DEFAULT_LINES.zone(left) == default_zone(left) == zone


@pytest.mark.parametrize(("params", "override", "lines"), [
    ({}, None, (0.50, 0.25, 0.10)),
    ({"zone_yellow_threshold": 0.3}, None, (0.50, 0.30, 0.10)),
    ({"zone_yellow_threshold": "0.3", "zone_orange_threshold": "0.2"}, None, (0.50, 0.30, 0.20)),  # numeric strings
    ({"zone_yellow_threshold": "lots", "zone_green_threshold": None}, None, (0.50, 0.25, 0.10)),  # unreadable: the default
    ({"zone_yellow_threshold": 0.3}, {"yellow": 0.4}, (0.50, 0.40, 0.10)),
    ({"zone_green_threshold": 0.7}, {"orange": 0.05}, (0.70, 0.25, 0.05)),  # a line it leaves out is the params'
    ({"zone_yellow_threshold": 0.3}, {}, (0.50, 0.30, 0.10)),  # an empty override is none
    ({"zone_yellow_threshold": 0.3}, [0.4], (0.50, 0.30, 0.10)),  # nor is one that isn't a dict
    ({}, {"green": "0.6", "yellow": 0.4, "orange": 0.2}, (0.60, 0.40, 0.20)),
])
def test_the_lines_from_params_and_a_services_own(params, override, lines):
    assert zone_lines(params, override) == lines


@pytest.mark.parametrize(("params", "override"), [
    ({}, None),
    ({"zone_green_threshold": "0.7", "zone_yellow_threshold": 0.35, "zone_orange_threshold": "nope"}, None),
    ({"zone_yellow_threshold": 0.3}, {"green": 0.9, "yellow": 0.6, "orange": 0.45}),
    ({"zone_yellow_threshold": 0.3}, {"orange": 0.05}),
    ({"zone_yellow_threshold": 0.3}, {}),
])
async def test_the_agent_reads_its_lines_through_zones_unchanged(eb_agent, params, override):
    service = f"svc-{uuid.uuid4().hex[:8]}"
    eb_agent.config = AgentConfig(params=params)
    if override is not None:
        await eb_agent.memory.set(override_key(service), override)

    lines = zone_lines(params, override)

    assert eb_agent._zone_thresholds(service) == lines
    assert eb_agent._zone_thresholds() == zone_lines(params)  # no service: the params' lines
    for left in (0.0, 0.05, 0.1, 0.15, 0.2, 0.25, 0.3, 0.35, 0.4, 0.45, 0.5, 0.6, 0.7, 0.9, 1.0):
        assert eb_agent._classify_zone(left, service=service) == lines.zone(left)


@pytest.mark.parametrize(("lines", "at_risk"), [
    ((0.50, 0.25, 0.10), 0.25),
    ((0.60, 0.40, 0.20), 0.40),
    ((0.50, 0.60, 0.10), 0.50),  # yellow over green: orange starts at the green line
    ((0.30, 0.30, 0.30), 0.30),
    ((0.50, 0.25, 0.40), 0.25),  # orange over yellow: no yellow zone, orange still at the yellow line
])
def test_the_at_risk_line_is_where_the_zone_turns_orange(lines, at_risk):
    """Orange or red exactly at or under it, whatever order a person put the lines in."""
    zone_lines_ = ZoneLines(*lines)
    assert zone_lines_.at_risk_line == at_risk
    for tenth in range(1001):
        left = tenth / 1000
        assert (zone_lines_.zone(left) in ("orange", "red")) == (left <= zone_lines_.at_risk_line), left


@pytest.mark.parametrize(("params", "override", "lines"), [
    ({}, {"yellow": None}, (0.50, 0.25, 0.10)),
    ({"zone_yellow_threshold": 0.3}, {"green": 0.6, "yellow": "lots"}, (0.60, 0.30, 0.10)),
    ({}, {"green": [0.6], "orange": {"x": 1}}, (0.50, 0.25, 0.10)),
])
def test_a_line_of_a_services_own_that_cant_be_read_is_the_params_line(params, override, lines):
    """As an unreadable param is the default: a row saved some other way than PUT .../thresholds (which
    checks each is a number) neither stops the SLO's measurement nor the agent's zone."""
    assert zone_lines(params, override) == lines


async def test_lines_another_process_saved_are_read_on_the_agents_next_cycle(eb_agent):
    """Split roles: PUT .../thresholds runs in the api process, which saves the service's own lines; the
    worker's agent loaded its memory before. Its next cycle reads them, as an SLO's measurement does."""
    service = f"svc-{uuid.uuid4().hex[:8]}"
    await eb_agent.memory.set(override_key(service), {"yellow": 0.3})
    await eb_agent.memory.set("burn_history", {"kept": True})
    unsaved = override_key(f"{service}-b")
    await storage.save_agent_memory(get_tenant_id(), AGENT, {
        override_key(service): {"green": 0.6, "yellow": 0.4, "orange": 0.2}, unsaved: {"yellow": 0.45},
    })
    eb_agent.memory.set_sync(unsaved, {"yellow": 0.2})
    assert eb_agent._zone_thresholds(service) == (0.5, 0.3, 0.1)  # this process's copy, until the next cycle

    await eb_agent.observe()

    assert eb_agent._zone_thresholds(service) == (0.6, 0.4, 0.2)
    assert eb_agent._zone_thresholds(service) == (await zone_book(get_tenant_id())).lines(service)
    assert eb_agent.memory.get("burn_history") == {"kept": True}  # other keys as they were
    assert eb_agent.memory.get(unsaved) == {"yellow": 0.2}  # written here and not saved yet: kept


async def test_lines_another_process_cleared_are_gone_on_the_agents_next_cycle(eb_agent):
    service = f"svc-{uuid.uuid4().hex[:8]}"
    await eb_agent.memory.set(override_key(service), {"yellow": 0.4})
    await storage.save_agent_memory(get_tenant_id(), AGENT, {override_key(service): None})

    await eb_agent.observe()

    assert eb_agent._zone_thresholds(service) == DEFAULT_LINES


async def test_the_agents_cycle_runs_on_when_its_lines_cant_be_read_again(eb_agent, monkeypatch):
    """Storage that can't answer keeps the lines this process last read, as the agent's settings do."""
    service = f"svc-{uuid.uuid4().hex[:8]}"
    await eb_agent.memory.set(override_key(service), {"yellow": 0.4})

    async def _unavailable(*_args, **_kwargs):
        raise TimeoutError("pool timeout")

    monkeypatch.setattr(storage, "load_agent_memory_prefix", _unavailable)
    await eb_agent.observe()

    assert eb_agent._zone_thresholds(service) == (0.5, 0.4, 0.1)


async def test_the_book_reads_only_the_error_budget_agents_keys():
    """Another agent's key with the same name is not the service's own lines."""
    service = f"svc-{uuid.uuid4().hex[:8]}"
    await storage.save_agent_memory(get_tenant_id(), "slo-agent", {override_key(service): {"yellow": 0.6}})

    assert (await zone_book(get_tenant_id())).lines(service) == DEFAULT_LINES


def test_a_services_own_lines_keep_their_memory_key():
    """Lines saved before still apply: the key PUT /api/error-budget/services/{service}/thresholds wrote."""
    assert override_key("checkout") == "zone_thresholds_checkout"


async def test_the_book_reads_the_saved_params_and_this_tenants_own_lines(eb_agent):
    here = get_tenant_id()
    await storage.save_agent_settings(here, AGENT, AgentConfig(params={"zone_yellow_threshold": 0.3}), "test")
    await eb_agent.memory.set(override_key("checkout"), {"green": 0.6, "yellow": 0.4, "orange": 0.2})
    await eb_agent.memory.set("zone_thresholdsXcheckout", {"yellow": 0.9})  # not the key: no LIKE wildcard reads it
    await eb_agent.memory.set("burn_history", {"checkout": []})
    elsewhere = f"test_{uuid.uuid4().hex[:8]}"
    set_tenant_id(elsewhere)
    try:
        await eb_agent.memory.set(override_key("search"), {"yellow": 0.45})
        await storage.save_agent_settings(elsewhere, AGENT, AgentConfig(params={"zone_yellow_threshold": 0.5}), "test")
    finally:
        set_tenant_id(here)

    book = await zone_book(here)

    assert dict(book.params) == {"zone_yellow_threshold": 0.3}
    assert dict(book.overrides) == {override_key("checkout"): {"green": 0.6, "yellow": 0.4, "orange": 0.2}}
    assert book.lines("checkout") == (0.6, 0.4, 0.2)
    assert book.lines("search") == (0.5, 0.3, 0.1)  # the other tenant's own lines aren't this one's
    assert book.lines(None) == (0.5, 0.3, 0.1)
    assert (await zone_book(elsewhere)).lines("search") == (0.5, 0.45, 0.1)


async def test_a_tenant_that_saved_nothing_has_the_default_lines():
    book = await zone_book(get_tenant_id())
    assert book == ZoneBook()
    assert book.lines("checkout") == DEFAULT_LINES
