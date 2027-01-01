"""A channel added after a budget warning was raised never gets that warning, only the ones after it.

    raised ──▶ the channels there were ──▶ one that was down: sent it again while it holds
       └── a channel added since ──▶ nothing, at a later cycle or after a restart; the next warning, yes

A channel's ``created_at`` decides, which an edit leaves alone. By traffic in each store:
``telemetry_store/test_budget_warning_reaches_channels.py``.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents.error_budget import warning_delivery
from agenttel_server.data.storage import storage
from agenttel_server.models.notification import NotificationChannel
from agenttel_server.platform.notifications import notification_service
from tests.kit.receivers import (  # noqa: F401 - receivers is a fixture
    CHANNEL_CONFIG,
    add_channel,
    receivers,
)
from tests.sli_traffic import restarted
from tests.test_budget_warnings_reach_channels import (  # noqa: F401 - agent and checkout are fixtures
    ORANGE,
    _bell,
    _cycles,
    _warn,
    agent,
    checkout,
)


@pytest.fixture(autouse=True)
def every_cycle(monkeypatch) -> None:
    """The cycles here run within milliseconds: a channel that's down is tried at each."""
    monkeypatch.setattr(warning_delivery, "_LONGEST_WAIT", timedelta(0))


async def test_a_channel_added_since_never_gets_a_warning_that_still_holds(agent, receivers, checkout):  # noqa: F811
    slack, email = await add_channel("slack"), await add_channel("email")
    await _cycles(agent, checkout, ORANGE, ORANGE)
    await add_channel("webhook")

    await _cycles(agent, checkout, ORANGE, ORANGE)
    agent = restarted(agent)  # only what's in Postgres
    await agent.memory.load()
    await _cycles(agent, checkout, ORANGE, ORANGE)

    assert receivers.copies() == {email: 1, slack: 1}
    assert len(await _bell()) == 1


async def test_nor_when_a_channel_that_was_down_is_sent_it_again(agent, receivers, checkout):  # noqa: F811
    """The same send goes over every channel that's on."""
    slack, webhook = await add_channel("slack"), await add_channel("webhook")
    receivers.down.add(webhook)
    await _cycles(agent, checkout, ORANGE, ORANGE)
    added = await add_channel("slack")
    await _cycles(agent, checkout, ORANGE)
    assert receivers.copies() == {slack: 1}

    receivers.down.clear()
    await _cycles(agent, checkout, ORANGE)

    assert receivers.copies() == {slack: 1, webhook: 1}
    assert added not in receivers.tried


async def test_nor_one_added_while_the_warning_goes_out(agent, receivers, checkout, monkeypatch):  # noqa: F811
    slack = await add_channel("slack")
    read, reads = notification_service.channels_on, []

    async def added_meanwhile() -> list[NotificationChannel]:
        reads.append(await read())
        if len(reads) == 1:
            await add_channel("webhook")
        return await read()

    monkeypatch.setattr(notification_service, "channels_on", added_meanwhile)
    await _warn(agent, "high")

    assert reads and receivers.copies() == {slack: 1}


@pytest.mark.parametrize(("zone", "to_the_old_one"), [("red", 2), ("orange", 1)], ids=["a worse zone", "the same zone"])
async def test_a_channel_added_since_gets_the_next_warning(agent, receivers, zone, to_the_old_one):  # noqa: F811
    """In the same zone within a day it stays in the bell for the channel that has the first, not for this one."""
    slack = await add_channel("slack")
    await _warn(agent, "high")
    webhook = await add_channel("webhook")

    await _warn(agent, "high", zone=zone)

    assert receivers.copies() == {slack: to_the_old_one, webhook: 1}


async def test_an_edit_doesnt_make_a_channel_a_new_one(agent, receivers, checkout, client):  # noqa: F811
    """Down when the warning was raised, then given another address: it was there, so it's still sent it."""
    slack = await add_channel("slack")
    before = await storage.get_channel(slack)
    receivers.down.add(slack)
    await _cycles(agent, checkout, ORANGE, ORANGE)

    for change in ({"enabled": False}, {"enabled": True, "config": {"webhook_url": "https://hooks.slack.com/services/T0/B0/new"}}):
        assert (await client.patch(f"/api/notifications/channels/{slack}", json=change)).status_code == 200
    receivers.down.clear()
    await _cycles(agent, checkout, ORANGE)

    after = await storage.get_channel(slack)
    assert before is not None and after is not None
    assert after.config != before.config and after.created_at == before.created_at
    assert receivers.copies() == {slack: 1}


@pytest.mark.parametrize("created_at", ["", "last year", "2026-01-01 00:00:00", "2026-01-01T00:00:00Z"])
async def test_an_old_row_whose_time_reads_another_way_still_gets_warnings(agent, receivers, created_at):  # noqa: F811
    old = f"slack-{uuid.uuid4().hex[:6]}"
    await storage.save_channel(NotificationChannel(
        id=old, channel_type="slack", config=CHANNEL_CONFIG["slack"], created_at=created_at,
    ))

    await _warn(agent, "high")

    assert receivers.copies() == {old: 1}


async def test_the_bell_gets_it_when_the_channels_cant_be_read_and_they_do_later(agent, receivers, checkout, monkeypatch):  # noqa: F811
    slack = await add_channel("slack")

    async def fails() -> list[NotificationChannel]:
        raise ConnectionError

    with monkeypatch.context() as broken:
        broken.setattr(notification_service, "channels_on", fails)
        await _cycles(agent, checkout, ORANGE, ORANGE)
        assert receivers.copies() == {} and len(await _bell()) == 1

    await _cycles(agent, checkout, ORANGE)

    assert receivers.copies() == {slack: 1} and len(await _bell()) == 1


def test_a_channel_added_the_moment_it_was_raised_was_there():
    at = datetime.now(timezone.utc)
    channel = NotificationChannel(id="slack-1", channel_type="slack", created_at=at.isoformat())
    assert warning_delivery._there_at(at, channel)
    assert not warning_delivery._there_at(at - timedelta(microseconds=1), channel)
