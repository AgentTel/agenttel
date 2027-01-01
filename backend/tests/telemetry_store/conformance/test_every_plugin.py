"""The suite runs on every plugin this server loads, and the built-in and fake ones have something to say in it."""

from __future__ import annotations

import pytest

from agenttel_server.plugins import BUILTIN_PLUGINS, loaded_plugins
from tests.telemetry_store.conformance.plugins import EVERY_PLUGIN, FAKE, installed
from tests.telemetry_store.conformance.traffic import outage, play


def test_every_plugin_of_this_server_is_one_of_the_cases():
    built_in = [name for name, _ in BUILTIN_PLUGINS]
    assert {"slo", "error_budget"} <= set(built_in)
    assert [plugin.name for plugin in loaded_plugins()] == [*built_in, *sorted(set(installed()) - set(built_in))]
    assert [*(plugin.name for plugin in loaded_plugins()), FAKE] == EVERY_PLUGIN


@pytest.mark.parametrize("plugin", ["slo", "error_budget", FAKE], indirect=True)
async def test_an_outage_makes_a_plugin_that_alerts_send_its_alert(each_store, now, isolated_test_tenant, trial, plugin):
    """So a case where none may be sent, or each once, is one these plugins can fail."""
    await play(each_store, outage(now, isolated_test_tenant))
    watched = trial(plugin)

    await watched.turns()

    assert len(await watched.alerts()) == 1
