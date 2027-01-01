"""The plugins the suite runs on.

    this server's  built-in, then installed (entry points): loaded already, as main.py was imported
    the fake one   loaded here from an entry point of its own, by the real ``load_plugins``
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from importlib.metadata import EntryPoint, entry_points

import pytest
from fastapi import FastAPI

from agenttel_server import plugins
from agenttel_server.platform import policy
from agenttel_server.plugins import AgentFactory

FAKE = "fake"
_HERE = __name__.rpartition(".")[0]
_FAKE_MODULE = f"{_HERE}.fake_plugin"


def installed() -> dict[str, str]:
    """This server's plugins: name -> the module that registers it."""
    named = {name: target.partition(":")[0] for name, target in plugins.BUILTIN_PLUGINS}
    return named | {ep.name: ep.module for ep in entry_points(group=plugins.ENTRY_POINT_GROUP)}


# Each case's parameters: every plugin this server loaded, and the good fake one.
EVERY_PLUGIN = [*(plugin.name for plugin in plugins.loaded_plugins()), FAKE]
# These decide something on an outage, so a case about what they do on one is one they can fail.
ACTS_ON_AN_OUTAGE = {"slo", "error_budget", FAKE}


@dataclass(frozen=True)
class Plugin:
    name: str
    agents: tuple[AgentFactory, ...]


def loaded(name: str) -> Plugin:
    return Plugin(name, _agents_of(name))


def _agents_of(name: str) -> tuple[AgentFactory, ...]:
    return tuple(factory for plugin, factory in plugins._state.agent_factories if plugin == name)


def load_fake(monkeypatch: pytest.MonkeyPatch, register: str = "register", *, app: FastAPI | None = None,
              auth_deps: Sequence[object] = (), module: str = _FAKE_MODULE) -> Plugin:
    """The fake plugin, or one that breaks a rule (``register``: which), installed for this test alone."""
    entry = EntryPoint(name=FAKE, value=f"{module}:{register}", group=plugins.ENTRY_POINT_GROUP)
    for name in ("_plugin_safe", "_plugin_approval_required", "_plugin_follows_policy", "_plugin_caps"):
        monkeypatch.setattr(policy, name, type(getattr(policy, name))(getattr(policy, name)))
    caps = policy.policy_engine.tenant_caps  # a plugin's caps change the engine's, or give it some
    monkeypatch.setattr(policy.policy_engine, "_tenant_caps", caps)
    if caps is not None:
        monkeypatch.setattr(caps, "caps", caps.caps)
    with monkeypatch.context() as patched:
        patched.setattr(plugins, "_state", plugins._PluginState())
        patched.setattr(plugins, "BUILTIN_PLUGINS", ())
        patched.setattr(plugins, "entry_points", lambda group: [entry])
        assert [one.name for one in plugins.load_plugins(app or FastAPI(), auth_deps, required=set())] == [FAKE]
        return loaded(FAKE)
