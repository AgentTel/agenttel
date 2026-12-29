"""A plugin's routes answer, and show one tenant nothing of another's (tests/test_tenant_isolation_sweep.py's sweep)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest

from agenttel_server.main import _auth_deps, app
from agenttel_server.platform.context import set_tenant_id
from tests.telemetry_store.conformance.fake_plugin import ROUTE
from tests.telemetry_store.conformance.plugins import EVERY_PLUGIN, FAKE, Plugin, load_fake, loaded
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


async def _swept(client, tenant_b: str, trial: Trial, paths: list[str]) -> Sweep:
    tenant_a, mark = f"test_{uuid.uuid4().hex[:8]}", f"isomark{uuid.uuid4().hex[:10]}"
    values = await _seed_tenant_a(tenant_a, mark)
    for agent in trial.agents:
        agent._emit_log("info", f"{mark} from tenant A's cycle")
    set_tenant_id(tenant_b)
    return await sweep(client, paths, values, mark, [agent.id for agent in trial.agents])


def _shown_by(plugin: str) -> list[str]:
    """Every agent's routes, which each of the plugin's agents answers, and the fake plugin's own. An installed
    plugin's own are in the sweep of the whole API."""
    paths = [path for path in get_routes() if "{agent_id}" in path]
    return [*paths, ROUTE] if plugin == FAKE else paths


@pytest.mark.parametrize("name", EVERY_PLUGIN)
async def test_its_routes_answer_and_show_nothing_of_another_tenant(
    client, isolated_test_tenant, trial, monkeypatch, routes_put_back, name,
):
    plugin = _mounted(monkeypatch, "register") if name == FAKE else loaded(name)

    found = await _swept(client, isolated_test_tenant, trial(plugin), _shown_by(name))

    assert (found.leaks, found.errors) == ([], [])
    assert found.swept or not plugin.agents


async def test_a_route_that_shows_another_tenants_data_is_caught(client, isolated_test_tenant, trial, monkeypatch, routes_put_back):
    plugin = _mounted(monkeypatch, "register_shows_another_tenants_log")

    found = await _swept(client, isolated_test_tenant, trial(plugin), _shown_by(FAKE))

    assert (found.leaks, found.errors) == ([f"200 GET {ROUTE}"], [])


async def test_a_route_that_fails_is_caught(client, isolated_test_tenant, trial, monkeypatch, routes_put_back):
    plugin = _mounted(monkeypatch, "register_has_a_route_that_fails")

    found = await _swept(client, isolated_test_tenant, trial(plugin), _shown_by(FAKE))

    assert (found.leaks, found.errors) == ([], [f"GET {ROUTE}: RuntimeError"])
