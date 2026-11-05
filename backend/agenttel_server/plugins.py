"""Plugins: how agents and add-ons extend the platform.

Every agent is a plugin, built-in or installed. A plugin is a ``register(ctx)``
function that tells the platform what it adds: its agent, routes and tables.
Built-in plugins are listed in ``BUILTIN_PLUGINS``; installed
packages expose theirs through the ``agenttel.plugins`` entry point group.

The agent plugin API is experimental: ``register(ctx)``, ``PluginContext``, and the
``BaseAgent`` and ``AgentRuntime`` an agent builds on may change in any minor release.
``AGENT_API_VERSION`` goes up with each change that could break a plugin. A plugin
declares the version it was built for as ``AGENT_API_VERSION`` in its plugin module (the
one its entry point names), and only a plugin that declares this core's version loads.

    import of main.py
      └─ load_plugins(app, auth_deps)
           ├─ BUILTIN_PLUGINS, in order        ┐
           ├─ entry points, sorted by name     ┴─ for each plugin:
           │                                      1. import its module, read AGENT_API_VERSION:
           │                                         another version, or none → not loaded,
           │                                         and an error in the log says why;
           │                                         a built-in → PluginLoadError (a build error)
           │                                      2. register(ctx): add_agent / add_router /
           │                                         add_schema / add_viewer_tools /
           │                                         add_viewer_writes / set_tenant_retention
           │     import or register() raises → PluginLoadError naming the plugin (startup stops)
           └─ required check: settings.required_plugins not loaded → PluginLoadError, with why

    lifespan, after the core storage is initialized
      └─ run_plugin_startup(runtime, apply_schema)
           ├─ apply each plugin's DDL (idempotent, after the core schema)
           ├─ build_agents(agent_registry, runtime)   one agent per add_agent, in load order
           └─ hand the retention pass a plugin's per-tenant limits, if one set them

The core never imports an installed plugin package; it only finds it through
its entry point.
"""

from __future__ import annotations

import importlib
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, entry_points
from importlib.metadata import version as dist_version
from typing import TYPE_CHECKING, Any, Optional

from fastapi import APIRouter, FastAPI

if TYPE_CHECKING:
    from agenttel_server.agents.base import BaseAgent
    from agenttel_server.agents.registry import AgentRegistry
    from agenttel_server.agents.runtime import AgentRuntime
    from agenttel_server.platform.retention import TenantRetention

logger = logging.getLogger(__name__)

ENTRY_POINT_GROUP = "agenttel.plugins"

# The agent plugin API's version. Raise it with any change to register(ctx), PluginContext,
# BaseAgent or AgentRuntime that could break a plugin built for this one, and update the
# AGENT_API_VERSION each plugin in this repo declares.
AGENT_API_VERSION = 1

# Built-in plugins: (name, "module:function"), loaded first and in this order.
BUILTIN_PLUGINS: tuple[tuple[str, str], ...] = (
    ("slo", "agenttel_server.agents.slo.plugin:register"),
    ("error_budget", "agenttel_server.agents.error_budget.plugin:register"),
)

AgentFactory = Callable[[Optional["AgentRuntime"]], "BaseAgent"]
SchemaApplier = Callable[[str], Awaitable[None]]


class PluginLoadError(RuntimeError):
    """A plugin failed to load, a built-in one is out of step, or a required one isn't loaded. Stops startup."""


@dataclass(frozen=True)
class LoadedPlugin:
    name: str
    version: str
    builtin: bool


class PluginContext:
    """What a plugin's ``register(ctx)`` may add. One context per plugin.

    Experimental, like the rest of the agent plugin API: it may change in any minor
    release, and ``AGENT_API_VERSION`` goes up when a change could break a plugin.
    """

    def __init__(self, name: str, app: FastAPI, auth_deps: Sequence[Any]) -> None:
        self.name = name
        self._app = app
        self._auth_deps = list(auth_deps)

    def add_router(
        self,
        router: APIRouter,
        *,
        prefix: str = "",
        tags: list[str] | None = None,
        auth: bool = True,
    ) -> None:
        """Mount routes. They require the same authentication as core routes unless auth=False."""
        kwargs: dict[str, Any] = {"prefix": prefix}
        if tags is not None:
            kwargs["tags"] = tags
        if auth:
            kwargs["dependencies"] = self._auth_deps
        self._app.include_router(router, **kwargs)

    def add_agent(self, factory: AgentFactory) -> None:
        """Add an agent, built at startup with the shared runtime (``factory(runtime)``)."""
        _state.agent_factories.append((self.name, factory))

    def add_viewer_tools(self, agent_id: str, tool_names: Iterable[str]) -> None:
        """Put tools on the read list: the ones a viewer may call over MCP.

        A tool is off it unless it is named here. Name one only when it changes nothing,
        stores nothing, spends no LLM tokens and can't lead to anything that does.
        """
        _state.viewer_tools.update((agent_id, name) for name in tool_names)

    def add_viewer_writes(self, routes: Mapping[str, str]) -> None:
        """Name the plugin's write routes a viewer may call: "METHOD /path" -> why.

        Every other write route must refuse a viewer, and the role sweep in the core's
        tests holds each plugin's routes to that too. Name one only when it changes
        nothing shared, like a query sent as a POST body.
        """
        _state.viewer_writes.update(routes)

    def add_schema(self, ddl: str) -> None:
        """Add tables. Applied after the core schema at every startup, so it must be idempotent."""
        _state.schemas.append((self.name, ddl))

    def set_tenant_retention(self, resolver: TenantRetention) -> None:
        """Set how long a tenant's control-plane rows are kept. Only one plugin may.

        Without it, every tenant follows the install's settings. Telemetry retention
        isn't touched: it always follows the settings.
        """
        if _state.tenant_retention is not None:
            raise ValueError(f"tenant retention is already set by plugin '{_state.tenant_retention[0]}'")
        _state.tenant_retention = (self.name, resolver)


class _PluginState:
    def __init__(self) -> None:
        self.loaded: list[LoadedPlugin] = []
        self.agent_factories: list[tuple[str, AgentFactory]] = []
        self.schemas: list[tuple[str, str]] = []
        self.viewer_tools: set[tuple[str, str]] = set()
        self.viewer_writes: dict[str, str] = {}
        self.tenant_retention: tuple[str, TenantRetention] | None = None
        # Plugins not loaded because of the version they declare: name -> why.
        self.refused: dict[str, str] = {}
        self.done = False


_state = _PluginState()


def _core_version() -> str:
    try:
        return dist_version("agenttel-server")
    except PackageNotFoundError:
        return "dev"


def _resolve(target: str) -> Callable[[PluginContext], None]:
    module_name, _, attr = target.partition(":")
    return getattr(importlib.import_module(module_name), attr)


def _api_version_refusal(declared: object) -> str | None:
    """Why a plugin that declares this AGENT_API_VERSION can't load here; None when it can."""
    if declared is None:
        return (
            "it declares no AGENT_API_VERSION, so it doesn't say which version of the agent "
            f"plugin API it was built for (this AgentTel's is {AGENT_API_VERSION})"
        )
    if type(declared) is not int:
        return f"its AGENT_API_VERSION is {declared!r}, not a whole number (this AgentTel's is {AGENT_API_VERSION})"
    if declared != AGENT_API_VERSION:
        return (
            f"it was built for version {declared} of the agent plugin API, "
            f"and this AgentTel's is {AGENT_API_VERSION}"
        )
    return None


def _register(
    name: str,
    module_name: str,
    load: Callable[[], Callable[[PluginContext], None]],
    version: str,
    builtin: bool,
    app: FastAPI,
    auth_deps: Sequence[Any],
) -> None:
    try:
        register = load()
        declared = getattr(importlib.import_module(module_name), "AGENT_API_VERSION", None)
    except Exception as exc:
        raise PluginLoadError(f"Plugin '{name}' failed to load: {exc}") from exc
    refusal = _api_version_refusal(declared)
    if refusal is not None and builtin:
        # A built-in plugin ships with the core, so this is a build error, not an operator's choice.
        raise PluginLoadError(
            f"Plugin '{name}' (built-in) not loaded: {refusal}. Built-in plugins ship with this "
            "AgentTel and declare its version, so this is a build error."
        )
    if refusal is not None:
        _state.refused[name] = refusal
        logger.error(
            "Plugin '%s' (%s) not loaded: %s. Install a release of it built for version %d.",
            name, "built-in" if builtin else version, refusal, AGENT_API_VERSION,
        )
        return
    try:
        register(PluginContext(name, app, auth_deps))
    except Exception as exc:
        raise PluginLoadError(f"Plugin '{name}' failed to load: {exc}") from exc
    _state.loaded.append(LoadedPlugin(name=name, version=version, builtin=builtin))
    logger.info("Loaded plugin %s (%s)", name, "built-in" if builtin else version)


def load_plugins(
    app: FastAPI,
    auth_deps: Sequence[Any] = (),
    required: set[str] | None = None,
) -> list[LoadedPlugin]:
    """Load built-in plugins, then installed ones. Calling it again is a no-op."""
    if _state.done:
        return list(_state.loaded)

    builtin_names = {name for name, _ in BUILTIN_PLUGINS}
    core_version = _core_version()
    for name, target in BUILTIN_PLUGINS:
        module_name = target.partition(":")[0]
        _register(name, module_name, lambda t=target: _resolve(t), core_version, True, app, auth_deps)

    for ep in sorted(entry_points(group=ENTRY_POINT_GROUP), key=lambda e: e.name):
        if ep.name in builtin_names:
            raise PluginLoadError(f"Plugin '{ep.name}' is both built-in and installed")
        ep_version = ep.dist.version if ep.dist is not None else "unknown"
        _register(ep.name, ep.module, ep.load, ep_version, False, app, auth_deps)

    if required is None:
        from agenttel_server.config import settings

        required = settings.required_plugins
    missing = sorted(set(required) - {p.name for p in _state.loaded})
    if missing:
        # A plugin refused for its version is installed: it needs a release built for this core.
        problems = [
            f"Required plugin '{name}' not loaded: {_state.refused[name]}. Install a release of it "
            f"built for version {AGENT_API_VERSION}, or remove it from AGENTTEL_REQUIRED_PLUGINS."
            for name in missing
            if name in _state.refused
        ]
        absent = [name for name in missing if name not in _state.refused]
        if absent:
            problems.append(
                "Required plugin(s) not installed: " + ", ".join(absent)
                + ". Install them or remove them from AGENTTEL_REQUIRED_PLUGINS."
            )
        raise PluginLoadError(" ".join(problems))

    _state.done = True
    return list(_state.loaded)


def build_agents(registry: AgentRegistry, runtime: AgentRuntime | None = None) -> int:
    """Build one agent per ``add_agent`` call, in plugin load order, and register it."""
    for _name, factory in _state.agent_factories:
        registry.register(factory(runtime))
    return len(_state.agent_factories)


async def apply_plugin_schemas(apply_schema: SchemaApplier) -> None:
    """Apply every loaded plugin's tables (idempotent DDL), in load order."""
    for name, ddl in _state.schemas:
        try:
            await apply_schema(ddl)
        except Exception as exc:
            raise PluginLoadError(f"Plugin '{name}' schema failed to apply: {exc}") from exc


async def run_plugin_startup(runtime: AgentRuntime | None, apply_schema: SchemaApplier) -> None:
    """Apply plugin tables, build every plugin's agent, hand over a plugin's retention limits."""
    await apply_plugin_schemas(apply_schema)

    from agenttel_server.agents.registry import agent_registry
    from agenttel_server.platform.retention import retention_policy

    count = build_agents(agent_registry, runtime)
    logger.info("Built %d agent(s) from %d plugin(s)", count, len(_state.loaded))
    retention_policy.set_tenant_retention(_state.tenant_retention[1] if _state.tenant_retention else None)


def viewer_tools() -> frozenset[tuple[str, str]]:
    """The (agent_id, tool_name) pairs a viewer may call over MCP (``add_viewer_tools``)."""
    return frozenset(_state.viewer_tools)


def viewer_writes() -> dict[str, str]:
    """The plugins' write routes a viewer may call, "METHOD /path" -> why (``add_viewer_writes``)."""
    return dict(_state.viewer_writes)


def loaded_plugins() -> list[LoadedPlugin]:
    return list(_state.loaded)

