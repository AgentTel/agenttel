"""Plugin loading: built-in plugins, installed entry points, required plugins, startup."""

from __future__ import annotations

import importlib
import logging
import sys
import types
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

# The fake entry points below name this module, so it declares the version a plugin built for
# this core declares.
AGENT_API_VERSION = plugins.AGENT_API_VERSION


@dataclass
class _FakeEntryPoint:
    name: str
    register: Callable
    dist: object | None = None
    module: str = __name__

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
    with pytest.raises(PluginLoadError) as err:
        plugins.load_plugins(FastAPI(), required={"present", "absent"})
    assert str(err.value) == (
        "Required plugin(s) not installed: absent. Install them or remove them from AGENTTEL_REQUIRED_PLUGINS."
    )


def test_name_both_builtin_and_installed_is_an_error(fresh):
    fresh.setattr(plugins, "BUILTIN_PLUGINS", (("dup", "agenttel_server.plugins:loaded_plugins"),))
    fresh.setattr(plugins, "_resolve", lambda target: (lambda ctx: None))
    _install(fresh, _FakeEntryPoint("dup", lambda ctx: None))
    with pytest.raises(PluginLoadError, match="both built-in and installed"):
        plugins.load_plugins(FastAPI(), required=set())


def test_builtins_load_before_installed_and_installed_are_sorted(fresh):
    order: list[str] = []
    fresh.setattr(plugins, "BUILTIN_PLUGINS", (("b1", f"{__name__}:unused"), ("b0", f"{__name__}:unused")))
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


_NOT_DECLARED = object()


def _plugin_module(monkeypatch, name: str, declared: object) -> str:
    """A plugin module that declares this AGENT_API_VERSION (or none), importable by name."""
    module = types.ModuleType(name)
    if declared is not _NOT_DECLARED:
        module.AGENT_API_VERSION = declared
    monkeypatch.setitem(sys.modules, name, module)
    return name


@pytest.mark.parametrize(
    ("declared", "why"),
    [
        (plugins.AGENT_API_VERSION + 1, f"built for version {plugins.AGENT_API_VERSION + 1} of the agent plugin API"),
        (plugins.AGENT_API_VERSION - 1, f"built for version {plugins.AGENT_API_VERSION - 1} of the agent plugin API"),
        (_NOT_DECLARED, "declares no AGENT_API_VERSION"),
        (str(plugins.AGENT_API_VERSION), "not a whole number"),
        (float(plugins.AGENT_API_VERSION), "not a whole number"),
        (True, "not a whole number"),
    ],
    ids=["newer", "older", "none", "a string", "a float", "a bool"],
)
def test_a_plugin_built_for_another_api_version_is_not_loaded_and_the_log_says_why(fresh, caplog, declared, why):
    calls: list[str] = []
    module = _plugin_module(fresh, "acme_agenttel_plugin", declared)
    _install(
        fresh,
        _FakeEntryPoint("acme", lambda ctx: calls.append(ctx.name), dist=types.SimpleNamespace(version="2.3.0"), module=module),
        _FakeEntryPoint("current", lambda ctx: calls.append(ctx.name)),
    )

    with caplog.at_level(logging.ERROR, logger="agenttel_server.plugins"):
        loaded = plugins.load_plugins(FastAPI(), required=set())

    assert calls == ["current"], "a refused plugin's register(ctx) never runs; the others still load"
    assert [p.name for p in loaded] == ["current"]
    [record] = [r for r in caplog.records if r.levelno == logging.ERROR]
    line = record.getMessage()
    assert line.startswith("Plugin 'acme' (2.3.0) not loaded: ")
    assert why in line
    assert f"this AgentTel's is {plugins.AGENT_API_VERSION}" in line
    assert line.endswith(f"Install a release of it built for version {plugins.AGENT_API_VERSION}.")


def test_a_plugin_that_declares_this_api_version_loads(fresh, caplog):
    module = _plugin_module(fresh, "acme_agenttel_plugin", plugins.AGENT_API_VERSION)
    _install(fresh, _FakeEntryPoint("acme", lambda ctx: None, module=module))
    with caplog.at_level(logging.ERROR, logger="agenttel_server.plugins"):
        assert [p.name for p in plugins.load_plugins(FastAPI(), required=set())] == ["acme"]
    assert not [r for r in caplog.records if r.levelno == logging.ERROR]


def test_the_version_is_read_from_the_module_the_entry_point_names(fresh):
    """Not from wherever register() was defined: a package may re-export it."""
    defined_elsewhere = _plugin_module(fresh, "acme_agenttel_impl", plugins.AGENT_API_VERSION + 1)
    named = _plugin_module(fresh, "acme_agenttel_plugin", plugins.AGENT_API_VERSION)

    def register(ctx):
        pass

    register.__module__ = defined_elsewhere
    _install(fresh, _FakeEntryPoint("acme", register, module=named))
    assert [p.name for p in plugins.load_plugins(FastAPI(), required=set())] == ["acme"]


def _refused_required(version: int) -> str:
    """The startup error's part for a required plugin 'acme' that declares another version."""
    core = plugins.AGENT_API_VERSION
    return (
        f"Required plugin 'acme' not loaded: it was built for version {version} of the agent plugin API, "
        f"and this AgentTel's is {core}. Install a release of it built for version {core}, "
        "or remove it from AGENTTEL_REQUIRED_PLUGINS."
    )


def test_a_required_plugin_built_for_another_api_version_stops_startup_and_says_why(fresh):
    """It is installed, so the advice is a release built for this core, not to install it."""
    module = _plugin_module(fresh, "acme_agenttel_plugin", plugins.AGENT_API_VERSION + 1)
    _install(fresh, _FakeEntryPoint("acme", lambda ctx: None, module=module))
    with pytest.raises(PluginLoadError) as err:
        plugins.load_plugins(FastAPI(), required={"acme"})
    assert str(err.value) == _refused_required(plugins.AGENT_API_VERSION + 1)
    assert "Install them" not in str(err.value)


def test_required_plugins_refused_and_not_installed_each_get_their_own_advice(fresh):
    module = _plugin_module(fresh, "acme_agenttel_plugin", plugins.AGENT_API_VERSION + 1)
    _install(fresh, _FakeEntryPoint("acme", lambda ctx: None, module=module))
    with pytest.raises(PluginLoadError) as err:
        plugins.load_plugins(FastAPI(), required={"acme", "absent"})
    assert str(err.value) == (
        _refused_required(plugins.AGENT_API_VERSION + 1)
        + " Required plugin(s) not installed: absent. Install them or remove them from AGENTTEL_REQUIRED_PLUGINS."
    )


@pytest.mark.parametrize(
    ("declared", "why"),
    [
        (
            plugins.AGENT_API_VERSION + 1,
            f"it was built for version {plugins.AGENT_API_VERSION + 1} of the agent plugin API, "
            f"and this AgentTel's is {plugins.AGENT_API_VERSION}",
        ),
        (_NOT_DECLARED, "it declares no AGENT_API_VERSION"),
    ],
    ids=["newer", "none"],
)
def test_a_builtin_plugin_out_of_step_stops_startup_as_a_build_error(fresh, caplog, declared, why):
    """A built-in ships with the core: no operator can install another release of it."""
    calls: list[str] = []
    module = _plugin_module(fresh, "stale_builtin_plugin", declared)
    fresh.setattr(plugins, "BUILTIN_PLUGINS", (("stale", f"{module}:register"),))
    fresh.setattr(plugins, "_resolve", lambda target: (lambda ctx: calls.append(ctx.name)))
    _install(fresh, _FakeEntryPoint("current", lambda ctx: calls.append(ctx.name)))

    with caplog.at_level(logging.ERROR, logger="agenttel_server.plugins"), pytest.raises(PluginLoadError) as err:
        plugins.load_plugins(FastAPI(), required=set())

    message = str(err.value)
    assert message.startswith(f"Plugin 'stale' (built-in) not loaded: {why}")
    assert message.endswith(". Built-in plugins ship with this AgentTel and declare its version, so this is a build error.")
    assert "Install" not in message
    assert "Install" not in caplog.text
    assert calls == [], "neither its register(ctx) nor a later plugin's runs"
    assert plugins.loaded_plugins() == []


def test_the_slo_plugin_out_of_step_stops_startup(monkeypatch):
    """The real built-in, through the real loader."""
    from agenttel_server.agents.slo import plugin as slo_plugin

    monkeypatch.setattr(plugins, "_state", plugins._PluginState())
    monkeypatch.setattr(plugins, "entry_points", lambda group: [])
    monkeypatch.setattr(slo_plugin, "AGENT_API_VERSION", plugins.AGENT_API_VERSION + 1)
    with pytest.raises(PluginLoadError, match=r"^Plugin 'slo' \(built-in\) not loaded: it was built for version"):
        plugins.load_plugins(FastAPI(), required=set())
    assert plugins.loaded_plugins() == []


def test_every_plugin_here_declares_the_core_api_version():
    """The built-in plugins, and any installed in this environment, are built for this core."""
    modules = [target.partition(":")[0] for _, target in plugins.BUILTIN_PLUGINS]
    modules += [ep.module for ep in entry_points(group=plugins.ENTRY_POINT_GROUP)]
    declared = {name: getattr(importlib.import_module(name), "AGENT_API_VERSION", None) for name in modules}
    assert declared == dict.fromkeys(modules, plugins.AGENT_API_VERSION)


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
