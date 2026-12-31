"""A budget at a zone's edge doesn't send its warning to the channels each time it crosses (``QUIET_FOR``).

    high ──▶ bell, channels    recovers, high again within a day ──▶ bell only
                               a worse zone within the day ────────▶ bell, channels
                               high again after a day ─────────────▶ bell, channels

Each channel answers for itself: one that missed the first is sent the next.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents.error_budget import agent as error_budget_agent
from agenttel_server.agents.error_budget import handlers, warning_delivery
from agenttel_server.agents.error_budget.warning_delivery import (
    KeptWarning,
    WarningDelivery,
    forget_warning,
)
from agenttel_server.models import agent as agent_models
from agenttel_server.models.notification import NotificationChannel
from agenttel_server.platform.notifications import Alert, notification_service
from tests.kit.receivers import add_channel, receivers  # noqa: F401 - receivers is a fixture
from tests.sli_traffic import restarted
from tests.test_budget_warnings_reach_channels import (  # noqa: F401 - agent and checkout are fixtures
    GREEN,
    LINK,
    ORANGE,
    TITLE,
    YELLOW,
    _bell,
    _cycles,
    _deploy_burned,
    _warn,
    agent,
    checkout,
)

HOUR = timedelta(hours=1)


class Clock:
    def __init__(self) -> None:
        self.now = datetime.now(timezone.utc)


@pytest.fixture
def clock(monkeypatch) -> Clock:
    """The time a warning is decided, raised and sent at, moved by the test."""
    pinned = Clock()

    class PinnedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return pinned.now

    for module in (error_budget_agent, agent_models, handlers, warning_delivery):
        monkeypatch.setattr(module, "datetime", PinnedDatetime)
    return pinned


@pytest.mark.parametrize(("better", "in_the_bell"), [(GREEN, 2), (YELLOW, 3)], ids=["green", "yellow"])
async def test_back_in_the_same_zone_within_a_day_stays_in_the_bell(agent, receivers, checkout, better, in_the_bell):  # noqa: F811
    channels = [await add_channel(kind) for kind in ("slack", "webhook", "email")]

    await _cycles(agent, checkout, ORANGE, ORANGE, better, better, ORANGE, ORANGE, ORANGE)

    assert receivers.copies() == dict.fromkeys(sorted(channels), 1)
    assert len(await _bell()) == in_the_bell  # yellow's own medium warning too


async def test_a_restart_between_the_two_doesnt_send_it_again(agent, receivers, checkout):  # noqa: F811
    slack = await add_channel("slack")
    await _cycles(agent, checkout, ORANGE, ORANGE, GREEN)

    agent = restarted(agent)  # only what's in Postgres
    await agent.memory.load()
    await _cycles(agent, checkout, ORANGE, ORANGE, ORANGE)

    assert receivers.copies() == {slack: 1}
    assert len(await _bell()) == 2


async def test_a_worse_zone_within_the_day_reaches_the_channels(agent, receivers, checkout):  # noqa: F811
    slack = await add_channel("slack")
    await _cycles(agent, checkout, ORANGE, ORANGE, GREEN)

    await _warn(agent, "critical", zone="red")

    assert receivers.copies() == {slack: 2}
    assert len(await _bell()) == 2


async def test_a_better_zone_than_the_last_sent_stays_in_the_bell(agent, receivers, checkout):  # noqa: F811
    """After red, orange is no news for the channels, nor is a high warning in yellow after orange."""
    slack = await add_channel("slack")
    for zone in ("yellow", "orange", "red"):
        await _warn(agent, "high", zone=zone)
    assert receivers.copies() == {slack: 3}

    for zone in ("orange", "yellow", "red"):
        await _warn(agent, "high", zone=zone)

    assert receivers.copies() == {slack: 3}
    assert len(await _bell()) == 6


@pytest.mark.parametrize(("after", "copies"), [(24 * HOUR - timedelta(seconds=1), 1), (24 * HOUR, 2)], ids=["within", "after"])
async def test_the_same_zone_goes_to_the_channels_again_after_a_day(agent, receivers, clock, after, copies):  # noqa: F811
    slack = await add_channel("slack")
    clock.now += timedelta(minutes=1)  # the channel was there
    await _warn(agent, "high")
    await _warn(agent, "medium", zone="yellow")
    clock.now += after
    await _warn(agent, "high")

    assert receivers.copies() == {slack: copies}
    assert len(await _bell()) == 3


async def test_the_daily_repeat_reaches_the_channels_however_long_the_first_took(agent, receivers, clock):  # noqa: F811
    """The agent warns again a day after it decided the last one, which was raised after that."""
    slack = await add_channel("slack")
    orange = {**_deploy_burned("orange", ORANGE), "deploy_correlations": [], "service_assessments": [
        {"service": "checkout", "zone": "orange", "min_budget_remaining": ORANGE},
    ]}
    clock.now += timedelta(minutes=1)
    assert await agent.decide(orange) == []
    first = await agent.decide(orange)
    clock.now += timedelta(seconds=30)  # its turn comes late
    await agent.act_on_decided(first)
    await notification_service.stop_background_sends(grace_seconds=5)
    assert receivers.copies() == {slack: 1}

    clock.now += 24 * HOUR - timedelta(seconds=30)  # a day after it was decided
    assert await agent.decide(orange) == []
    await agent.act_on_decided(await agent.decide(orange))
    await notification_service.stop_background_sends(grace_seconds=5)

    assert receivers.copies() == {slack: 2}
    assert len(await _bell()) == 2


async def test_the_day_counts_from_the_last_one_sent(agent, receivers, clock):  # noqa: F811
    """One that stayed in the bell doesn't start the day again, and isn't sent once the day is over."""
    slack = await add_channel("slack")
    clock.now += timedelta(minutes=1)
    await _warn(agent, "high")
    clock.now += 20 * HOUR
    await _warn(agent, "high")
    clock.now += 5 * HOUR
    kept = warning_delivery.kept_warning(agent.memory, "checkout")
    again = await agent._warnings_to_send_again({"checkout": {"zone": "orange"}}, [])
    assert receivers.copies() == {slack: 1} and kept is not None and again == []

    await _warn(agent, "high")
    assert receivers.copies() == {slack: 2}


async def test_a_milder_warning_is_the_bells_alone_whatever_went_before(agent, receivers):  # noqa: F811
    slack = await add_channel("slack")
    await _warn(agent, "high")

    await _warn(agent, "medium", zone="red")
    await _warn(agent, "low", zone="red")

    assert receivers.copies() == {slack: 1}
    assert len(await _bell()) == 3


async def test_a_channel_that_missed_the_first_is_sent_the_next(agent, receivers, checkout):  # noqa: F811
    slack, webhook = await add_channel("slack"), await add_channel("webhook")
    receivers.down.add(webhook)
    await _cycles(agent, checkout, ORANGE, ORANGE, GREEN)
    receivers.down.clear()

    await _cycles(agent, checkout, ORANGE, ORANGE)

    assert receivers.copies() == {slack: 1, webhook: 1}


async def test_a_deploy_to_roll_back_always_goes_and_counts_for_no_zone(agent, receivers, checkout):  # noqa: F811
    slack = await add_channel("slack")
    await agent.act_on_decided(await agent.decide(_deploy_burned("orange", ORANGE)))
    await _cycles(agent, checkout, ORANGE, ORANGE, GREEN)
    assert receivers.copies() == {slack: 2}  # the deploy's, then the zone's own

    other = _deploy_burned("orange", ORANGE)
    other["deploy_correlations"][0]["deploy_version"] = "1.2.4"  # type: ignore[index]
    await agent.act_on_decided(await agent.decide(other))
    await _cycles(agent, checkout, GREEN, ORANGE, ORANGE)

    assert receivers.copies() == {slack: 3}  # the second deploy's, and not the zone's again


async def test_a_deploys_warning_neither_ends_nor_restarts_the_zones_day(agent, receivers, clock):  # noqa: F811
    """It goes while the zone's own are kept back, and the next of those still is, until a day after the last one sent."""
    slack = await add_channel("slack")
    clock.now += timedelta(minutes=1)
    await _warn(agent, "high")
    clock.now += HOUR
    await _warn(agent, "high")
    assert receivers.copies() == {slack: 1}

    clock.now += 19 * HOUR
    await agent.act_on_decided(await agent.decide(_deploy_burned("orange", ORANGE)))
    await notification_service.stop_background_sends(grace_seconds=5)
    assert receivers.copies() == {slack: 2}

    clock.now += HOUR
    await _warn(agent, "high")
    assert receivers.copies() == {slack: 2}

    clock.now += 3 * HOUR
    await _warn(agent, "high")
    assert receivers.copies() == {slack: 3}
    assert len(await _bell()) == 5


@pytest.mark.parametrize("decided_at", [None, "not a time", "2026-01-01T00:00:00"], ids=["none", "no time", "no zone"])
async def test_a_record_whose_decision_time_cant_be_read_goes_by_when_it_was_raised(agent, receivers, clock, decided_at):  # noqa: F811
    slack = await add_channel("slack")
    clock.now += timedelta(minutes=1)
    await _warn(agent, "high")
    clock.now += HOUR
    await _warn(agent, "high")  # kept, and the channel was sent the one before
    key = "warning_kept_checkout"
    await agent.memory.set(key, {**agent.memory.get(key), "decided_at": decided_at})

    assert await agent._warnings_to_send_again({"checkout": {"zone": "orange"}}, []) == []
    assert receivers.copies() == {slack: 1}


# --- one that never went ------------------------------------------------------------------------


SLACK = NotificationChannel(id="slack-1", channel_type="slack")


def _delivery(agent, minutes: float, *, about_deploy: bool = False) -> WarningDelivery:  # noqa: F811
    at = datetime.now(timezone.utc) + timedelta(minutes=minutes)
    return WarningDelivery(agent.memory, KeptWarning(
        "checkout", "orange", at, Alert(TITLE, f"raised at {at}", "high", LINK), about_deploy=about_deploy,
    ), [SLACK])


async def test_one_that_was_over_before_it_went_keeps_no_later_one_back(agent):  # noqa: F811
    first, second = _delivery(agent, 0), _delivery(agent, 30)
    await first.keep()
    assert await first.taken("slack-1")
    await forget_warning(agent.memory, "checkout")  # the budget recovered while it waited in the channel's line
    assert not await first.still_wanted("slack-1")

    await second.keep()
    assert second.owed("slack-1") is not None


@pytest.mark.parametrize("a_deploys_between", [False, True])
async def test_one_that_failed_after_a_later_one_was_raised_keeps_no_later_one_back(agent, a_deploys_between):  # noqa: F811
    first, deploys, second = _delivery(agent, 0), _delivery(agent, 10, about_deploy=True), _delivery(agent, 30)
    await first.keep()
    assert await first.taken("slack-1")
    if a_deploys_between:
        await deploys.keep()
        assert await deploys.taken("slack-1")
    await second.keep()
    assert second.owed("slack-1") is None  # the first is still on its way

    await first.not_sent("slack-1")

    assert second.owed("slack-1") is not None


async def test_one_that_missed_leaves_the_one_before_it_standing(agent):  # noqa: F811
    """Has orange's, missed red's: orange again within the day is still no news."""
    first, again = _delivery(agent, 0), _delivery(agent, 30)
    await first.keep()
    assert await first.taken("slack-1")
    red = WarningDelivery(agent.memory, KeptWarning(
        "checkout", "red", datetime.now(timezone.utc) + timedelta(minutes=10), Alert(TITLE, "red", "critical", LINK),
    ), [SLACK])
    await red.keep()
    assert await red.taken("slack-1")
    await red.not_sent("slack-1")
    await again.keep()

    assert again.owed("slack-1") is None
