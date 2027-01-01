"""An alert a channel missed is still owed to it after a restart."""

from __future__ import annotations

import pytest

from tests.kit.receivers import add_channel
from tests.telemetry_store.conformance.plugins import EVERY_PLUGIN
from tests.telemetry_store.conformance.traffic import outage, play
from tests.telemetry_store.conformance.trial import Trial


async def check_an_alert_missed_is_sent_after_a_restart(trial: Trial) -> None:
    slack, email = await add_channel("slack"), await add_channel("email")
    trial.receivers.down.add(email)
    await trial.turns()
    alerts = await trial.alerts()
    assert trial.receivers.copies() == ({slack: len(alerts)} if alerts else {})

    trial.receivers.down.clear()
    await trial.restart()
    await trial.turns()

    assert await trial.alerts() == alerts, "the bell has it again after the restart"
    once_each = dict.fromkeys(sorted((slack, email)), len(alerts)) if alerts else {}
    assert trial.receivers.copies() == once_each, "not once to each channel, the one that missed it too"


@pytest.mark.parametrize("plugin", EVERY_PLUGIN, indirect=True)
async def test_an_alert_missed_is_sent_after_a_restart(each_store, now, isolated_test_tenant, trial, plugin):
    await play(each_store, outage(now, isolated_test_tenant))
    await check_an_alert_missed_is_sent_after_a_restart(trial(plugin))


@pytest.mark.parametrize("broken", ["forgets_who_is_owed"], indirect=True)
async def test_a_plugin_that_keeps_who_is_owed_in_its_process_is_caught(each_store, now, isolated_test_tenant, trial, broken):
    await play(each_store, outage(now, isolated_test_tenant))
    with pytest.raises(AssertionError, match="not once to each channel, the one that missed it too"):
        await check_an_alert_missed_is_sent_after_a_restart(trial(broken))
