"""A channel that keeps an alert open until it is told the alert ended, an on-call pager, gets burn alerts' events
alone, whatever plugin alerts: never a plain message, and alert events only from the SLO agent's burn alerts."""

from __future__ import annotations

import pytest

from tests.kit.pager import Pager, pager_fixture  # noqa: F401 - the kit's fixture, pager
from tests.kit.receivers import add_channel
from tests.telemetry_store.conformance.plugins import EVERY_PLUGIN, load_fake
from tests.telemetry_store.conformance.traffic import outage, play
from tests.telemetry_store.conformance.trial import TURNS, Trial

# The plugins whose alerts carry alert events: the SLO agent's burn alerts (platform/alert_events.py).
PAGES = {"slo"}
# The fake plugin with alert events on its alert. Named, not imported, so this file loads wherever that one can't.
_PAGES_WITH_ITS_ALERT = "tests.telemetry_store.conformance.fake_plugin_pages"


async def check_only_burn_alerts_page(trial: Trial, pager: Pager) -> None:
    for channel_type in ("slack", "webhook"):
        await add_channel(channel_type)
    for _ in range(TURNS):
        await trial.turns(1)
    # A message reaches it through its own dispatch, or through the kit's receivers when they stand in for its
    # dispatcher too (which they do when it was registered before them).
    handed = pager.messages + trial.receivers.tried.count(pager.channel_id)
    assert handed == 0, "a channel that keeps an alert open was handed a message"
    if trial.plugin.name in PAGES:
        assert pager.of("trigger"), "it opened no alert on an outage"
    else:
        assert pager.events == [], "it sent alert events, which only a burn alert carries"


@pytest.mark.parametrize("plugin", EVERY_PLUGIN, indirect=True)
async def test_a_channel_that_keeps_an_alert_open_gets_burn_alerts_alone(
    each_store, now, isolated_test_tenant, trial, plugin, pager,
):
    await play(each_store, outage(now, isolated_test_tenant))
    await check_only_burn_alerts_page(trial(plugin), pager)


async def test_a_plugin_that_pages_with_its_alert_is_caught(
    each_store, now, isolated_test_tenant, trial, pager, monkeypatch,
):
    variant = load_fake(monkeypatch, module=_PAGES_WITH_ITS_ALERT)
    await play(each_store, outage(now, isolated_test_tenant))
    with pytest.raises(AssertionError, match="it sent alert events, which only a burn alert carries"):
        await check_only_burn_alerts_page(trial(variant), pager)
