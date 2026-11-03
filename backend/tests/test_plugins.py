"""Plugin loading: built-in plugins, installed entry points, required plugins, startup."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from importlib.metadata import entry_points

import pytest
from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException
from fastapi.testclient import TestClient

from agenttel_server import plugins
from agenttel_server.agents.registry import AgentRegistry
from agenttel_server.platform.retention import retention_policy
from agenttel_server.plugins import PluginLoadError


@dataclass
class _FakeEntryPoint:
    name: str
    register: Callable
    dist: object | None = None

    def load(self) -> Callable:
        return self.register


async def _no_schema(ddl: str) -> None:
    pass


def _require_token(x_token: str | None = Header(None)) -> None:
    if x_token != "ok":
        raise HTTPException(status_code=401, detail="no token")


@pytest.fixture
def fresh(monkeypatch):
    """A clean plugin state with no built-ins and no installed plugins."""
    monkeypatch.setattr(plugins, "_state", plugins._PluginState())
    monkeypatch.setattr(plugins, "BUILTIN_PLUGINS", ())
    monkeypatch.setattr(plugins, "entry_points", lambda group: [])
    return monkeypatch


def _install(monkeypatch, *eps: _FakeEntryPoint) -> None:
    monkeypatch.setattr(plugins, "entry_points", lambda group: list(eps))


def test_no_plugins_loads_nothing(fresh):
    assert plugins.load_plugins(FastAPI(), required=set()) == []
    assert plugins.loaded_plugins() == []


def test_installed_plugin_routes_require_auth(fresh):
    router = APIRouter()

    @router.get("/hello")
    async def hello() -> dict:
        return {"hi": True}

    def register(ctx):
        ctx.add_router(router, prefix="/api/demo-plugin")

    _install(fresh, _FakeEntryPoint("demo", register))
    app = FastAPI()
    loaded = plugins.load_plugins(app, auth_deps=[Depends(_require_token)], required=set())

    assert [(p.name, p.builtin) for p in loaded] == [("demo", False)]
    client = TestClient(app)
    assert client.get("/api/demo-plugin/hello").status_code == 401
    assert client.get("/api/demo-plugin/hello", headers={"x-token": "ok"}).json() == {"hi": True}


def test_plugin_can_opt_out_of_auth(fresh):
    router = APIRouter()

    @router.get("/open")
    async def open_route() -> dict:
        return {}

    _install(fresh, _FakeEntryPoint("demo", lambda ctx: ctx.add_router(router, auth=False)))
    app = FastAPI()
    plugins.load_plugins(app, auth_deps=[Depends(_require_token)], required=set())
    assert TestClient(app).get("/open").status_code == 200


def test_a_plugin_names_the_writes_a_viewer_may_call(fresh):
    """The role sweep (test_write_route_roles.py) takes these as the plugins' exceptions."""
    def register(ctx):
        ctx.add_viewer_writes({"POST /api/demo-plugin/search": "a query in a body; stores nothing"})

    assert plugins.viewer_writes() == {}
    _install(fresh, _FakeEntryPoint("demo", register))
    plugins.load_plugins(FastAPI(), required=set())
    assert plugins.viewer_writes() == {"POST /api/demo-plugin/search": "a query in a body; stores nothing"}


def test_failing_plugin_stops_startup_and_names_it(fresh):
    def register(ctx):
        raise ImportError("missing dependency")

    _install(fresh, _FakeEntryPoint("broken", register))
    with pytest.raises(PluginLoadError, match="'broken'"):
        plugins.load_plugins(FastAPI(), required=set())


def test_missing_required_plugin_stops_startup(fresh):
    _install(fresh, _FakeEntryPoint("present", lambda ctx: None))
    with pytest.raises(PluginLoadError, match="absent"):
        plugins.load_plugins(FastAPI(), required={"present", "absent"})


def test_name_both_builtin_and_installed_is_an_error(fresh):
    fresh.setattr(plugins, "BUILTIN_PLUGINS", (("dup", "agenttel_server.plugins:loaded_plugins"),))
    fresh.setattr(plugins, "_resolve", lambda target: (lambda ctx: None))
    _install(fresh, _FakeEntryPoint("dup", lambda ctx: None))
    with pytest.raises(PluginLoadError, match="both built-in and installed"):
        plugins.load_plugins(FastAPI(), required=set())


def test_builtins_load_before_installed_and_installed_are_sorted(fresh):
    order: list[str] = []
    fresh.setattr(plugins, "BUILTIN_PLUGINS", (("b1", "x:y"), ("b0", "x:y")))
    fresh.setattr(plugins, "_resolve", lambda target: (lambda ctx: order.append(ctx.name)))
    _install(
        fresh,
        _FakeEntryPoint("zeta", lambda ctx: order.append(ctx.name)),
        _FakeEntryPoint("alpha", lambda ctx: order.append(ctx.name)),
    )
    plugins.load_plugins(FastAPI(), required=set())
    assert order == ["b1", "b0", "alpha", "zeta"]
    assert [p.builtin for p in plugins.loaded_plugins()] == [True, True, False, False]


def test_second_load_is_a_noop(fresh):
    calls: list[str] = []
    _install(fresh, _FakeEntryPoint("once", lambda ctx: calls.append(ctx.name)))
    app = FastAPI()
    plugins.load_plugins(app, required=set())
    plugins.load_plugins(app, required=set())
    assert calls == ["once"]


class _StubAgent:
    def __init__(self, agent_id: str, runtime: object) -> None:
        self.id = agent_id
        self.name = agent_id
        self.runtime = runtime

    async def execute(self, action):  # the registry registers it for approved actions
        return action


def test_build_agents_in_load_order_with_runtime(fresh):
    _install(
        fresh,
        _FakeEntryPoint("a", lambda ctx: ctx.add_agent(lambda rt: _StubAgent("a-agent", rt))),
        _FakeEntryPoint("b", lambda ctx: ctx.add_agent(lambda rt: _StubAgent("b-agent", rt))),
    )
    plugins.load_plugins(FastAPI(), required=set())
    registry = AgentRegistry()
    runtime = object()
    assert plugins.build_agents(registry, runtime) == 2
    built = [registry.get("a-agent"), registry.get("b-agent")]
    assert all(agent is not None and agent.runtime is runtime for agent in built)


async def test_startup_applies_schema_before_building_agents(fresh):
    events: list[str] = []

    def register(ctx):
        ctx.add_schema("CREATE TABLE IF NOT EXISTS t (id TEXT)")
        ctx.add_agent(lambda rt: events.append("agent") or _StubAgent("x-agent", rt))

    _install(fresh, _FakeEntryPoint("x", register))
    plugins.load_plugins(FastAPI(), required=set())

    async def apply_schema(ddl: str) -> None:
        events.append("schema")

    fresh.setattr("agenttel_server.agents.registry.agent_registry", AgentRegistry())
    await plugins.run_plugin_startup(None, apply_schema)
    assert events == ["schema", "agent"]


async def test_schema_failure_names_the_plugin(fresh):
    _install(fresh, _FakeEntryPoint("bad-ddl", lambda ctx: ctx.add_schema("CREATE TABLE")))
    plugins.load_plugins(FastAPI(), required=set())

    async def apply_schema(ddl: str) -> None:
        raise RuntimeError("syntax error")

    with pytest.raises(PluginLoadError, match="'bad-ddl'"):
        await plugins.run_plugin_startup(None, apply_schema)


async def test_startup_hands_a_plugins_tenant_retention_to_the_pass(fresh):
    async def limits(tenant_id, configured):
        return configured

    fresh.setattr(retention_policy, "_tenant_retention", None)
    _install(fresh, _FakeEntryPoint("keeps", lambda ctx: ctx.set_tenant_retention(limits)))
    plugins.load_plugins(FastAPI(), required=set())
    fresh.setattr("agenttel_server.agents.registry.agent_registry", AgentRegistry())

    await plugins.run_plugin_startup(None, _no_schema)

    assert retention_policy._tenant_retention is limits


async def test_with_no_plugin_setting_it_the_pass_uses_the_settings(fresh):
    async def stale(tenant_id, configured):
        return configured

    fresh.setattr(retention_policy, "_tenant_retention", stale)
    plugins.load_plugins(FastAPI(), required=set())
    fresh.setattr("agenttel_server.agents.registry.agent_registry", AgentRegistry())

    await plugins.run_plugin_startup(None, _no_schema)

    assert retention_policy._tenant_retention is None


def test_two_plugins_cannot_both_set_tenant_retention(fresh):
    async def limits(tenant_id, configured):
        return configured

    def register(ctx):
        ctx.set_tenant_retention(limits)

    _install(fresh, _FakeEntryPoint("first", register), _FakeEntryPoint("second", register))
    with pytest.raises(PluginLoadError, match="second.*already set by plugin 'first'"):
        plugins.load_plugins(FastAPI(), required=set())


@pytest.mark.skipif(
    bool(entry_points(group=plugins.ENTRY_POINT_GROUP)),
    reason="installed plugins add their own agents",
)
def test_open_source_build_registers_exactly_slo_and_error_budget(monkeypatch):
    """With no plugins installed, the real loader yields the two built-in agents and nothing else."""
    monkeypatch.setattr(plugins, "_state", plugins._PluginState())
    loaded = plugins.load_plugins(FastAPI(), required=set())
    registry = AgentRegistry()
    plugins.build_agents(registry)

    assert [p.name for p in loaded] == ["slo", "error_budget"]
    assert {a.id for a in registry.list_all()} == {"slo-agent", "error-budget-agent"}
