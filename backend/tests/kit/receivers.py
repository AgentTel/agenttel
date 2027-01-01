"""Stand-ins for the servers behind Slack, webhook and email channels.

    slack = await add_channel("slack")
    ... an agent raises an alert, which the real ``notification_service.send_alert`` hands to every channel ...
    await receivers.settled()
    assert receivers.copies() == {slack: 1}

    receivers.down.add(slack)               a send to it fails: in ``tried``, not in ``got``
    receivers.held[slack] = asyncio.Event() a send to it waits until the event is set

Everything up to a dispatcher's last step is the app's own: which channels are on, one send for each, the
records, and who is owed the alert again.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator

import pytest

from agenttel_server.data.storage import storage
from agenttel_server.models.notification import NotificationChannel
from agenttel_server.platform.dispatchers.base import DeliveryOutcome
from agenttel_server.platform.notifications import notification_service

CHANNEL_CONFIG: dict[str, dict] = {
    "slack": {"webhook_url": "https://hooks.slack.com/services/T0/B0/kit"},
    "webhook": {"url": "https://pager.example.com/hook/kit"},
    "email": {"smtp_host": "mail.example.com", "to": "ops@example.com"},
}


class Receivers:
    """Stands in for every Slack, webhook and mail server: what each channel was sent, and which are down."""

    def __init__(self) -> None:
        self.got: list[tuple[str, str, str]] = []  # channel id, subject, body
        self.tried: list[str] = []
        self.down: set[str] = set()
        self.held: dict[str, asyncio.Event] = {}

    async def __call__(self, channel, recipient, subject, body, max_retries=3, still_wanted=None) -> DeliveryOutcome:
        """A dispatcher's ``deliver_with_retry``, with one try: ``still_wanted`` is only asked before a second."""
        self.tried.append(channel.id)
        if channel.id in self.held:
            await self.held[channel.id].wait()
        if channel.id in self.down:
            return DeliveryOutcome(delivered=False, problem="unreachable")
        self.got.append((channel.id, subject, body))
        return DeliveryOutcome(delivered=True)

    def copies(self) -> dict[str, int]:
        """How many messages each channel got, those that got none left out."""
        ids = [channel_id for channel_id, _, _ in self.got]
        return {channel_id: ids.count(channel_id) for channel_id in sorted(set(ids))}

    async def settled(self) -> None:
        """Every send now out has ended. One still held after 5 seconds is stopped, as at a shutdown."""
        await notification_service.stop_background_sends(grace_seconds=5)


@pytest.fixture
async def receivers(monkeypatch) -> AsyncIterator[Receivers]:
    """Every channel type's dispatcher sends here instead, for this test. No send outlives it."""
    stand_in = Receivers()
    for dispatcher in notification_service._dispatchers.values():
        monkeypatch.setattr(dispatcher, "deliver_with_retry", stand_in)
    yield stand_in
    await notification_service.stop_background_sends(grace_seconds=0)


async def add_channel(channel_type: str, *, enabled: bool = True) -> str:
    """A channel of this type in the test's tenant. Returns its id."""
    channel_id = f"{channel_type}-{uuid.uuid4().hex[:6]}"
    await storage.save_channel(NotificationChannel(
        id=channel_id, channel_type=channel_type, enabled=enabled, config=CHANNEL_CONFIG[channel_type],
    ))
    return channel_id
