"""Until when a budget warning is owed to whoever missed it (``agents/error_budget/warning_delivery.py``).

    sent again ──▶ while the service is in the zone it warned about, for a day, less and less often
                   (about a deploy: in a worse one too)
    not again ───▶ once a later warning about the service went out (a milder one ends all but a deploy's), its
                   budget recovered, it was frozen or unfrozen, or the agent only records
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents.error_budget import warning_delivery
from agenttel_server.agents.error_budget.warning_delivery import KeptWarning, WarningDelivery
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentConfig
from agenttel_server.models.notification import NotificationChannel
from agenttel_server.models.slo import SloBudget
from agenttel_server.platform.notifications import Alert, notification_service
from tests.kit.receivers import add_channel, receivers  # noqa: F401 - receivers is a fixture
from tests.sli_traffic import restarted
from tests.test_budget_warnings_reach_channels import (  # noqa: F401 - agent and checkout are fixtures
    GREEN,
    LINK,
    ORANGE,
    RED,
    TITLE,
    YELLOW,
    _bell,
    _cycles,
    _deploy_burned,
    _warn,
    agent,
    checkout,
)


@pytest.fixture
def every_cycle(monkeypatch) -> None:
    """The cycles here run within milliseconds: a channel that's down is tried at each."""
    monkeypatch.setattr(warning_delivery, "_LONGEST_WAIT", timedelta(0))


async def _again(agent) -> None:  # noqa: F811
    """What the agent decides to send again with checkout's budget in orange, sent."""
    zones = {"checkout": {"zone": "orange", "budget_remaining": ORANGE}}
    await agent.act_on_decided(await agent._warnings_to_send_again(zones, []))
    await notification_service.stop_background_sends(grace_seconds=5)


async def test_one_still_going_out_when_the_server_stops_goes_after_the_restart(agent, receivers, checkout, every_cycle):  # noqa: F811
    slack, stuck = await add_channel("slack"), await add_channel("webhook")
    receivers.held[stuck] = asyncio.Event()
    await storage.save_slo_budget(SloBudget(slo_id=checkout.id, budget_remaining=ORANGE, burn_rate=0.0))
    for _ in range(2):
        await agent.run_cycle()
    await notification_service.stop_background_sends(grace_seconds=0.2)
    assert receivers.copies() == {slack: 1}

    agent = restarted(agent)  # only what's in Postgres
    await agent.memory.load()
    receivers.held.clear()
    await _cycles(agent, checkout, ORANGE, ORANGE)

    assert receivers.copies() == {slack: 1, stuck: 1}
    assert len(await _bell()) == 1


async def test_a_later_warning_takes_the_place_of_one_still_owed(agent, receivers, checkout, every_cycle):  # noqa: F811
    slack = await add_channel("slack")
    receivers.down.add(slack)
    await _cycles(agent, checkout, ORANGE, ORANGE)
    await agent.act_on_decided(await agent.decide(_deploy_burned("orange", ORANGE)))
    await notification_service.stop_background_sends(grace_seconds=5)

    receivers.down.clear()
    await _cycles(agent, checkout, ORANGE, ORANGE)

    [(_, _, body)] = receivers.got
    assert "Consider rolling back checkout v1.2.3." in body


async def test_a_milder_warning_since_leaves_nothing_owed(agent, receivers, checkout, every_cycle):  # noqa: F811
    receivers.down.add(await add_channel("slack"))
    await _cycles(agent, checkout, ORANGE, ORANGE, YELLOW, YELLOW)
    assert len(await _bell()) == 2

    receivers.down.clear()
    await _cycles(agent, checkout, ORANGE)  # low again, for one cycle: not yet a new warning

    assert receivers.got == []


@pytest.mark.parametrize(("zone", "then"), [("green", YELLOW), ("yellow", YELLOW), ("green", RED)])
async def test_a_deploy_to_roll_back_is_still_owed_as_the_budget_falls(agent, receivers, checkout, every_cycle, zone, then):  # noqa: F811
    """The medium warning in yellow says nothing of the deploy, and stays in the bell. In red a person is asked about
    a freeze, and until then the service isn't frozen."""
    agent.config = AgentConfig(policy="require-approval")
    receivers.down.add(await add_channel("slack"))
    await agent.act_on_decided(await agent.decide(_deploy_burned(zone, GREEN if zone == "green" else YELLOW)))
    await _cycles(agent, checkout, then, then)

    receivers.down.clear()
    await _cycles(agent, checkout, then)

    [body] = [body for _, subject, body in receivers.got if subject == TITLE]
    assert body.endswith("Consider rolling back checkout v1.2.3.")


async def test_a_deploy_to_roll_back_is_still_owed_once_the_agent_froze_the_service(agent, receivers, checkout, every_cycle):  # noqa: F811
    receivers.down.add(await add_channel("slack"))
    await agent.act_on_decided(await agent.decide(_deploy_burned("yellow", YELLOW)))
    await _cycles(agent, checkout, RED, RED)
    assert await storage.get_active_deploy_freeze("checkout") is not None

    receivers.down.clear()
    await _cycles(agent, checkout, RED)

    [body] = [body for _, subject, body in receivers.got if subject == TITLE]
    assert body.endswith("Consider rolling back checkout v1.2.3.")


async def test_a_new_warning_raised_while_the_freeze_is_read_is_kept(agent, receivers, checkout, every_cycle, monkeypatch):  # noqa: F811
    """Two cycles at once: one about to end the old warning, its service frozen since, the other raising a new one."""
    slack = await add_channel("slack")
    receivers.down.add(slack)
    await _warn(agent, "high")
    await storage.start_deploy_freeze("checkout", "asked for", "someone")
    read = storage.get_active_deploy_freeze
    new = KeptWarning("checkout", "orange", datetime.now(timezone.utc), Alert(TITLE, "new", "high", LINK), frozen=True)

    async def raised_meanwhile(service: str):
        freeze = await read(service)
        await WarningDelivery(agent.memory, new, []).keep()
        return freeze

    monkeypatch.setattr(storage, "get_active_deploy_freeze", raised_meanwhile)
    await _again(agent)

    assert warning_delivery.kept_warning(agent.memory, "checkout") == new


@pytest.mark.parametrize("frozen_first", [False, True], ids=["frozen since", "unfrozen since"])
async def test_one_from_before_a_freeze_changed_isnt_sent_again(agent, receivers, checkout, every_cycle, frozen_first):  # noqa: F811
    """It says "deploy fixes only", or to hold deploys, and that's no longer what the agent's page says."""
    receivers.down.add(await add_channel("slack"))
    if frozen_first:
        await storage.start_deploy_freeze("checkout", "asked for", "someone")
    await _warn(agent, "high")
    [body] = await _bell()
    assert ("hold deploys" in body) == frozen_first

    if frozen_first:
        await storage.lift_deploy_freeze("checkout", "someone")
    else:
        await storage.start_deploy_freeze("checkout", "asked for", "someone")
    receivers.down.clear()
    await _again(agent)
    await _again(agent)

    assert receivers.got == []


@pytest.mark.parametrize("kept", [
    "not a record", {"raised_at": "2026-01-01T00:00:00+00:00"},
    {"raised_at": "2026-01-01T00:00:00", "zone": "orange", "subject": "s", "body": "b", "severity": "high", "link": None},
], ids=["no record", "no words", "a time without its zone"])
async def test_a_record_that_cant_be_read_is_forgotten_and_the_cycle_goes_on(agent, receivers, checkout, kept):  # noqa: F811
    slack = await add_channel("slack")
    await agent.memory.set("warning_kept_checkout", kept)

    await _cycles(agent, checkout, ORANGE)
    assert agent.memory.get("warning_kept_checkout") is None

    await _cycles(agent, checkout, ORANGE)
    assert receivers.copies() == {slack: 1}


async def test_a_budget_that_recovered_leaves_nothing_owed(agent, receivers, checkout, every_cycle):  # noqa: F811
    slack = await add_channel("slack")
    receivers.down.add(slack)
    await _cycles(agent, checkout, ORANGE, ORANGE, GREEN)

    receivers.down.clear()
    await _cycles(agent, checkout, GREEN, ORANGE)  # low again, for one cycle: not yet a new warning
    assert receivers.got == []

    await _cycles(agent, checkout, ORANGE)
    assert receivers.copies() == {slack: 1} and len(await _bell()) == 2


async def test_its_sent_again_only_for_a_day(agent, receivers, checkout, every_cycle, monkeypatch):  # noqa: F811
    receivers.down.add(await add_channel("slack"))
    await _cycles(agent, checkout, ORANGE, ORANGE)
    assert warning_delivery.KEPT_FOR.days == 1

    receivers.down.clear()
    monkeypatch.setattr(warning_delivery, "KEPT_FOR", timedelta(0))
    await _cycles(agent, checkout, ORANGE)

    assert receivers.got == []


async def test_a_channel_that_stays_down_is_tried_less_often(agent):  # noqa: F811
    """The wait is half the time the warning had been out when it last missed the channel."""
    now = datetime.now(timezone.utc)
    warning = KeptWarning("checkout", "orange", now - timedelta(minutes=16), Alert(TITLE, "low", "high", LINK))
    slack = NotificationChannel(id="slack-1", channel_type="slack", created_at=warning.raised_at.isoformat())
    delivery = WarningDelivery(agent.memory, warning, [slack])
    await delivery.keep()

    async def missed(minutes_ago: float) -> None:
        await agent.memory.set("warning_handed_checkout_to_slack-1", {
            "raised_at": warning.raised_at.isoformat(), "missed_at": (now - timedelta(minutes=minutes_ago)).isoformat(),
        })

    await missed(6)  # out for 10 minutes by then, so tried again after 5
    assert delivery.owed("slack-1") == warning.alert
    await missed(4)  # out for 12, so not before 6
    assert delivery.owed("slack-1") is None


async def test_nothing_is_sent_again_under_record_only(agent, receivers, checkout, every_cycle):  # noqa: F811
    slack = await add_channel("slack")
    receivers.down.add(slack)
    await _cycles(agent, checkout, ORANGE, ORANGE)
    receivers.down.clear()

    agent.config = AgentConfig(policy="record-only")
    await _cycles(agent, checkout, ORANGE)
    assert receivers.got == []

    agent.config = AgentConfig(policy="auto-approve")
    await _cycles(agent, checkout, ORANGE)
    assert receivers.copies() == {slack: 1}


async def test_one_that_ended_under_record_only_isnt_sent_after(agent, receivers, checkout, every_cycle):  # noqa: F811
    receivers.down.add(await add_channel("slack"))
    await _cycles(agent, checkout, ORANGE, ORANGE)
    receivers.down.clear()

    agent.config = AgentConfig(policy="record-only")
    await _cycles(agent, checkout, GREEN)
    agent.config = AgentConfig(policy="auto-approve")
    await _cycles(agent, checkout, ORANGE)  # low again, for one cycle: not yet a new warning

    assert receivers.got == []
