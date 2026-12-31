"""A plugin's routes answer, and show one tenant nothing of another's (tests/test_tenant_isolation_sweep.py's sweep)."""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from httpx import AsyncClient

from agenttel_server.main import _auth_deps, app
from agenttel_server.platform.context import set_tenant_id
from agenttel_server.platform.telemetry_store.base import TelemetryStore
from agenttel_server.platform.telemetry_store.series import present
from tests.telemetry_store.conformance.fake_plugin import AGENT_ID, ROUTE
from tests.telemetry_store.conformance.plugins import (
    ACTS_ON_AN_OUTAGE,
    EVERY_PLUGIN,
    FAKE,
    Plugin,
    load_fake,
    loaded,
)
from tests.telemetry_store.conformance.traffic import outage, play
from tests.telemetry_store.conformance.trial import Trial
from tests.test_tenant_isolation_sweep import Sweep, _seed_tenant_a, get_routes, sweep


@pytest.fixture
def routes_put_back() -> Iterator[None]:
    """The app's routes, as they were: a fake plugin's are on it for one test."""
    before = list(app.router.routes)
    yield
    app.router.routes[:] = before
    app.openapi_schema = None


def _mounted(monkeypatch, register: str) -> Plugin:
    plugin = load_fake(monkeypatch, register, app=app, auth_deps=_auth_deps)
    app.openapi_schema = None
    return plugin


@contextmanager
def _as(client: AsyncClient, tenant_id: str) -> Iterator[None]:
    """The client's requests made as another tenant."""
    was = client.headers["X-Test-Tenant"]
    client.headers["X-Test-Tenant"] = tenant_id
    try:
        yield
    finally:
        client.headers["X-Test-Tenant"] = was


async def _swept(client, store: TelemetryStore, tenant_b: str, trial: Trial, paths: list[str]) -> Sweep:
    """Tenant B's sweep, after the plugin's agents have had their cycles in tenant A, on an outage of a service
    named with A's mark. What they keep of A, wherever they keep it, is then there for B's requests to find."""
    tenant_a, mark = f"test_{uuid.uuid4().hex[:8]}", f"isomark{uuid.uuid4().hex[:10]}"
    values = await _seed_tenant_a(tenant_a, mark)
    service = f"{mark}-checkout"  # named by the outage alone, so A's seeded rows don't show it
    await play(store, outage(present(None), tenant_a, service=service))
    await trial.turns()
    for agent in trial.agents:
        agent._emit_log("info", f"{mark} from tenant A's cycle")
    agent_ids = [agent.id for agent in trial.agents]
    if trial.plugin.name in ACTS_ON_AN_OUTAGE:  # A sees its outage, and not only in the log lines put there
        with _as(client, tenant_a):
            own = await sweep(client, paths, values, service, agent_ids)
        assert [seen for seen in own.leaks if not re.search(r"/logs?$", seen)], "tenant A's cycle left nothing to find"
    set_tenant_id(tenant_b)
    return await sweep(client, paths, values, mark, agent_ids)


def _shown_by(plugin: str) -> list[str]:
    """Every agent's routes, which each of the plugin's agents answers, and the fake plugin's own. An installed
    plugin's own are in the sweep of the whole API."""
    paths = [path for path in get_routes() if "{agent_id}" in path]
    return [*paths, ROUTE] if plugin == FAKE else paths


@pytest.mark.parametrize("name", EVERY_PLUGIN)
async def test_its_routes_answer_and_show_nothing_of_another_tenant(
    client, memory_telemetry_store, isolated_test_tenant, trial, monkeypatch, routes_put_back, name,
):
    plugin = _mounted(monkeypatch, "register") if name == FAKE else loaded(name)

    found = await _swept(client, memory_telemetry_store, isolated_test_tenant, trial(plugin), _shown_by(name))

    assert (found.leaks, found.errors) == ([], [])
    assert found.swept or not plugin.agents


async def test_a_route_that_shows_another_tenants_data_is_caught(
    client, memory_telemetry_store, isolated_test_tenant, trial, monkeypatch, routes_put_back,
):
    plugin = _mounted(monkeypatch, "register_shows_another_tenants_log")

    found = await _swept(client, memory_telemetry_store, isolated_test_tenant, trial(plugin), _shown_by(FAKE))

    assert (found.leaks, found.errors) == ([f"200 GET {ROUTE}"], [])


async def test_a_plugin_that_keeps_what_it_shows_off_the_tenant_is_caught(
    client, memory_telemetry_store, isolated_test_tenant, trial, monkeypatch, routes_put_back,
):
    """Its view of tenant A's cycle is on its class, which tenant B's requests read too."""
    plugin = _mounted(monkeypatch, "register_keeps_what_it_shows_on_the_class")

    found = await _swept(client, memory_telemetry_store, isolated_test_tenant, trial(plugin), _shown_by(FAKE))

    assert found.leaks == [f"200 GET /api/agents/{AGENT_ID}/insights"]


async def test_a_route_that_fails_is_caught(
    client, memory_telemetry_store, isolated_test_tenant, trial, monkeypatch, routes_put_back,
):
    plugin = _mounted(monkeypatch, "register_has_a_route_that_fails")

    found = await _swept(client, memory_telemetry_store, isolated_test_tenant, trial(plugin), _shown_by(FAKE))

    assert (found.leaks, found.errors) == ([], [f"GET {ROUTE}: RuntimeError"])


async def test_a_route_that_answers_500_is_caught(
    client, memory_telemetry_store, isolated_test_tenant, trial, monkeypatch, routes_put_back,
):
    """It raised nothing, and it answered nothing: an error, named as one that raised is."""
    plugin = _mounted(monkeypatch, "register_has_a_route_that_answers_500")

    found = await _swept(client, memory_telemetry_store, isolated_test_tenant, trial(plugin), _shown_by(FAKE))

    assert (found.leaks, found.errors) == ([], [f"GET {ROUTE}: 500"])
