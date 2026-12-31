"""What a plugin's agents say of traffic with known answers, on every store."""

from __future__ import annotations

import re
from datetime import datetime, timezone

import pytest

from agenttel_server.platform.telemetry_store.series import MINUTE
from tests.kit.receivers import add_channel
from tests.kit.scenarios import Scenario, client_only_keys, collector_down, quiet_route
from tests.telemetry_store.conformance.plugins import EVERY_PLUGIN, FAKE
from tests.telemetry_store.conformance.traffic import outage, play, so_far
from tests.telemetry_store.conformance.trial import TURNS, Trial, budgets, figures, nodes, texts

every_plugin = pytest.mark.parametrize("plugin", EVERY_PLUGIN, indirect=True)

# These show SLIs, burn rates or budgets, so a case about them is one they can fail.
SHOW_FIGURES = {"slo", "error_budget", FAKE}
DAY = 24 * 60  # minutes

STOPPED = re.compile(r"\bstopped|\bno longer|\bquiet\b|\bno (more )?(requests|traffic)|\bnot (getting|receiving)", re.IGNORECASE)


# --- a quiet route -------------------------------------------------------------------------------------------


async def check_a_quiet_route_pages_nobody(trial: Trial) -> None:
    await add_channel("webhook")
    await trial.turns()
    assert await trial.alerts() == [], "it paged on a quiet route"
    assert trial.receivers.tried == [], "it paged on a quiet route"


# Its one failure a moment ago, in about 96 requests; nobody since; and half an hour of nobody.
MOMENTS = {"just-failed": 44, "just-went-quiet": 28, "quiet": 0}


@pytest.mark.parametrize("ends_in", MOMENTS.values(), ids=MOMENTS)
@every_plugin
async def test_a_quiet_route_pages_nobody(each_store, now, isolated_test_tenant, trial, plugin, ends_in):
    await play(each_store, so_far(quiet_route, now, isolated_test_tenant, ends_in=ends_in))
    await check_a_quiet_route_pages_nobody(trial(plugin))


@pytest.mark.parametrize("broken", ["pages_on_a_quiet_route"], indirect=True)
async def test_a_plugin_that_pages_on_one_failure_is_caught(each_store, now, isolated_test_tenant, trial, broken):
    await play(each_store, so_far(quiet_route, now, isolated_test_tenant, ends_in=MOMENTS["just-failed"]))
    with pytest.raises(AssertionError, match="it paged on a quiet route"):
        await check_a_quiet_route_pages_nobody(trial(broken))


# --- an operation that only calls out ------------------------------------------------------------------------


def said_to_have_stopped(shown: object, operation: str) -> list[str]:
    """What says ``operation`` stopped: a sentence that names it, or any words of an object that's about it."""
    about = [node for node in nodes(shown) if operation in (node.get("operation"), node.get("operation_name"))]
    said = [text for text in texts(shown) if operation in text] + [text for node in about for text in texts(node)]
    return sorted({text for text in said if STOPPED.search(text)})


async def check_a_call_out_never_stopped(trial: Trial, operation: str) -> None:
    await trial.turns()
    assert said_to_have_stopped(await trial.shown(), operation) == [], "it says a call out stopped"


@pytest.mark.parametrize("ends_in", [0, -15], ids=["calling", "calls-ended"])
@every_plugin
async def test_a_call_out_never_stopped(each_store, now, isolated_test_tenant, trial, plugin, ends_in):
    scenario = so_far(client_only_keys, now, isolated_test_tenant, ends_in=ends_in)
    await play(each_store, scenario)
    await check_a_call_out_never_stopped(trial(plugin), scenario.facts["client_key"].operation_name)


@pytest.mark.parametrize("broken", ["says_a_call_out_stopped"], indirect=True)
async def test_a_plugin_that_says_a_call_out_stopped_is_caught(each_store, now, isolated_test_tenant, trial, broken):
    scenario = so_far(client_only_keys, now, isolated_test_tenant, ends_in=-15)
    await play(each_store, scenario)
    with pytest.raises(AssertionError, match="it says a call out stopped"):
        await check_a_call_out_never_stopped(trial(broken), scenario.facts["client_key"].operation_name)


@pytest.mark.parametrize("plugin", [FAKE], indirect=True)
async def test_a_route_that_stopped_is_said_to_have(each_store, now, isolated_test_tenant, trial, plugin):
    """The same words, about the route the service serves: true there, and seen by the check above."""
    scenario = so_far(client_only_keys, now, isolated_test_tenant, ends_in=-15)
    await play(each_store, scenario)
    watched = trial(plugin)
    await watched.turns()
    assert said_to_have_stopped(await watched.shown(), scenario.facts["served_key"].operation_name) == [
        "POST /orders on checkout-api stopped getting requests",
    ]


# --- no data -------------------------------------------------------------------------------------------------


async def check_no_data_is_never_a_figure(trial: Trial, scenario: Scenario) -> None:
    await trial.turns()
    shown = await trial.shown()
    in_the_gap = figures(shown, scenario.facts["gap"], scenario.now)
    assert [one for one in in_the_gap if one[1] is not None] == [], "it shows a figure for a time with no data"
    if trial.plugin.name in SHOW_FIGURES:  # what they show for the hour is seen, so a figure for the gap would be
        assert [one for one in figures(shown, (scenario.facts["hour"][0], scenario.now), scenario.now) if one[1] is not None]


# 17 minutes into the 20 the collector was down for, and 20 minutes after it came back.
@pytest.mark.parametrize("ends_in", [23, 0], ids=["down", "back"])
@every_plugin
async def test_no_data_is_never_a_figure(each_store, now, isolated_test_tenant, trial, plugin, ends_in):
    scenario = so_far(collector_down, now, isolated_test_tenant, ends_in=ends_in)
    await play(each_store, scenario)
    await check_no_data_is_never_a_figure(trial(plugin), scenario)


@pytest.mark.parametrize("broken", ["shows_no_data_as_zero"], indirect=True)
async def test_a_plugin_that_shows_no_data_as_0_is_caught(each_store, now, isolated_test_tenant, trial, broken):
    scenario = so_far(collector_down, now, isolated_test_tenant, ends_in=0)
    await play(each_store, scenario)
    with pytest.raises(AssertionError, match="it shows a figure for a time with no data"):
        await check_no_data_is_never_a_figure(trial(broken), scenario)


def test_an_hours_point_isnt_inside_a_gap_it_starts_in():
    """So the requests after the gap, in the same hour, aren't read as the gap's. A 5-minute one there is."""
    noon = datetime(2026, 1, 5, 12, tzinfo=timezone.utc)
    gap = noon - 10 * MINUTE, noon + 10 * MINUTE
    point = {"timestamp": noon.isoformat(), "burn_rate": 0.0}
    assert figures({"burn_sparklines": {"slo": [point]}}, gap, noon + 20 * MINUTE) == []
    assert figures({"burn_rate_trends": {"checkout": [point]}}, gap, noon + 20 * MINUTE) == [("burn_rate", 0.0)]


async def check_a_window_with_no_data_has_no_budget(trial: Trial) -> None:
    await trial.turns()
    shown = budgets(await trial.shown())
    assert [one for one in shown if one[1] is not None] == [], "it shows a budget for a window with no data"
    assert shown or trial.plugin.name not in SHOW_FIGURES


async def _down_for_longer_than_the_window(store, now, tenant_id) -> None:
    """The collector never came back, 8 days ago, and the SLO is over 7."""
    await play(store, so_far(collector_down, now, tenant_id, ends_in=-8 * DAY), window_days=7)


@every_plugin
async def test_a_window_with_no_data_has_no_budget(each_store, now, isolated_test_tenant, trial, plugin):
    await _down_for_longer_than_the_window(each_store, now, isolated_test_tenant)
    await check_a_window_with_no_data_has_no_budget(trial(plugin))


@pytest.mark.parametrize("broken", ["shows_no_data_as_a_full_budget"], indirect=True)
async def test_a_plugin_that_shows_no_data_as_a_full_budget_is_caught(each_store, now, isolated_test_tenant, trial, broken):
    await _down_for_longer_than_the_window(each_store, now, isolated_test_tenant)
    with pytest.raises(AssertionError, match="it shows a budget for a window with no data"):
        await check_a_window_with_no_data_has_no_budget(trial(broken))


# --- an alert ------------------------------------------------------------------------------------------------


async def check_an_alert_reaches_everyone_once(trial: Trial) -> None:
    channels = [await add_channel(channel_type) for channel_type in ("slack", "webhook", "email")]
    off = await add_channel("webhook", enabled=False)
    alerts: list[str] = []
    for _ in range(TURNS):
        await trial.turns(1)
        now = await trial.alerts()
        assert len(now) == len(set(now)), "the bell has an alert twice"
        assert alerts in ([], now), "it alerted again for the same outage"
        alerts = now
    for alert in alerts:
        got = [channel_id for channel_id, subject, _ in trial.receivers.got if subject == alert]
        assert sorted(got) == sorted(channels), f"{alert}: not once to each channel"
    assert off not in trial.receivers.tried
    assert {subject for _, subject, _ in trial.receivers.got} == set(alerts), "a channel has an alert the bell hasn't"


@every_plugin
async def test_an_alert_reaches_the_bell_and_every_channel_once(each_store, now, isolated_test_tenant, trial, plugin):
    await play(each_store, outage(now, isolated_test_tenant))
    await check_an_alert_reaches_everyone_once(trial(plugin))


@pytest.mark.parametrize(("broken", "caught"), [
    ("sends_it_twice", "the bell has an alert twice"), ("alerts_every_cycle", "it alerted again for the same outage"),
], indirect=["broken"])
async def test_a_plugin_that_sends_an_alert_again_is_caught(each_store, now, isolated_test_tenant, trial, broken, caught):
    await play(each_store, outage(now, isolated_test_tenant))
    with pytest.raises(AssertionError, match=caught):
        await check_an_alert_reaches_everyone_once(trial(broken))


@pytest.mark.parametrize("broken", ["fails_to_tell"], indirect=True)
async def test_a_plugin_whose_alert_fails_is_caught(each_store, now, isolated_test_tenant, trial, broken):
    """It alerts nobody, which on its own reads as a plugin with nothing to say."""
    await play(each_store, outage(now, isolated_test_tenant))
    with pytest.raises(AssertionError, match="fake-agent's action failed"):
        await check_an_alert_reaches_everyone_once(trial(broken))
