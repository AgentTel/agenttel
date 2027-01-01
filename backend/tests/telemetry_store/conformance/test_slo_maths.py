"""A plugin's budget maths read an SLO's objective, never its target, which is milliseconds for a latency SLO.

    a run     each plugin on a latency SLO with traffic: every burn rate it shows for that time is a number
    the code  every plugin this server has is read in tests/test_slo_definition_guard.py; here, the fake one
"""

from __future__ import annotations

import ast
import sys
from collections.abc import Callable, Iterator
from datetime import timedelta
from pathlib import Path

import pytest

from agenttel_server.models.slo import SloType
from tests.telemetry_store.conformance import fake_plugin, fake_plugin_on_target
from tests.telemetry_store.conformance.plugins import EVERY_PLUGIN, FAKE, load_fake
from tests.telemetry_store.conformance.traffic import outage, play
from tests.telemetry_store.conformance.trial import Trial, figures
from tests.test_slo_definition_guard import target_in_maths, targets_in_plugin

# These show burn rates, so a case about them is one they can fail.
SHOW_BURN_RATES = {"slo", "error_budget", FAKE}
BURN_RATES = {"burn_rate", "short_burn_rate", "long_burn_rate"}


async def check_a_latency_slos_burn_rate_is_a_number(trial: Trial, now) -> None:
    """On a 300 ms SLO: read with its target where the objective belongs, a burn rate has no number."""
    await trial.turns()
    the_hour = (now - timedelta(hours=1), now)
    burn = [one for one in figures(await trial.shown(), the_hour, now) if one[0] in BURN_RATES]
    assert [one for one in burn if one[1] is None] == [], "a burn rate on a latency SLO with traffic isn't a number"
    assert burn or trial.plugin.name not in SHOW_BURN_RATES


@pytest.mark.parametrize("plugin", EVERY_PLUGIN, indirect=True)
async def test_a_latency_slos_burn_rate_is_a_number(each_store, now, isolated_test_tenant, trial, plugin):
    scenario = outage(now, isolated_test_tenant)
    await play(each_store, scenario, slo_type=SloType.LATENCY, target=300.0)
    await check_a_latency_slos_burn_rate_is_a_number(trial(plugin), scenario.now)


async def test_a_plugin_that_does_its_maths_on_a_target_is_caught_in_a_run(each_store, now, isolated_test_tenant, trial, monkeypatch):
    scenario = outage(now, isolated_test_tenant)
    await play(each_store, scenario, slo_type=SloType.LATENCY, target=300.0)
    on_target = load_fake(monkeypatch, module=fake_plugin_on_target.__name__)
    with pytest.raises(AssertionError, match="a burn rate on a latency SLO with traffic isn't a number"):
        await check_a_latency_slos_burn_rate_is_a_number(trial(on_target), scenario.now)


def _on_a_target(module) -> list[str]:
    source = Path(module.__file__).read_text()
    return [source.splitlines()[line - 1].strip() for line in target_in_maths(ast.parse(source))]


def test_the_good_plugin_does_its_maths_on_the_objective():
    assert _on_a_target(fake_plugin) == []


def test_a_plugin_that_does_its_maths_on_a_target_is_caught(monkeypatch):
    assert len(load_fake(monkeypatch, module=fake_plugin_on_target.__name__).agents) == 1  # it loads, and runs, as any does
    assert _on_a_target(fake_plugin_on_target) == [
        'return {"sli": None if bad is None else 1 - bad, "burn_rate": burn_rate(counts, slo.target)}',
    ]


@pytest.fixture
def on_target(tmp_path, monkeypatch) -> Iterator[Callable[..., str]]:
    """``on_target(maths, entry)``: a plugin whose copy of the maths reads the target is at ``maths``, and its
    entry point at ``entry``, both paths in a folder Python imports from; with ``namespace``, the outermost folder
    has no ``__init__.py``. Returns the entry point's module."""
    monkeypatch.syspath_prepend(str(tmp_path))
    made: list[str] = []

    def put(maths: str, entry: str, *, namespace: bool = False) -> str:
        for one in (maths, entry):
            path = tmp_path / one
            path.parent.mkdir(parents=True, exist_ok=True)
            for folder in path.parents[:-len(tmp_path.parents) - 1]:
                if not (namespace and folder.parent == tmp_path):
                    (folder / "__init__.py").touch()
        (tmp_path / maths).write_text(Path(fake_plugin_on_target.__file__).read_text())
        if entry != maths:
            (tmp_path / entry).write_text(f"from {_module(maths)} import AGENT_API_VERSION, register  # noqa: F401\n")
        made.append(_module(entry).partition(".")[0])
        return _module(entry)

    yield put
    for name in [name for name in sys.modules if name.partition(".")[0] in made]:
        del sys.modules[name]


def _module(path: str) -> str:
    return path.removesuffix(".py").replace("/", ".")


def test_a_plugin_alone_in_a_module_that_does_its_maths_on_a_target_is_caught(on_target):
    assert targets_in_plugin(on_target("acme_one.py", "acme_one.py")) == ["acme_one.py:19"]


def test_a_plugin_whose_entry_point_is_away_from_its_maths_is_caught(on_target):
    """Its entry point is in a sub-package, and its maths beside that, in the package it's part of."""
    assert targets_in_plugin(on_target("acme_plugin/maths.py", "acme_plugin/agents/plugin.py")) == ["maths.py:19"]


def test_a_plugin_in_a_namespace_package_is_read_from_its_own_package(on_target):
    """``acme_ns`` is a namespace others share: the plugin is ``acme_ns.agents``, the outermost package with a file."""
    entry = on_target("acme_ns/agents/maths.py", "acme_ns/agents/hook/plugin.py", namespace=True)
    assert targets_in_plugin(entry) == ["maths.py:19"]
