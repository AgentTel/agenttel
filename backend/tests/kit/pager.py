"""A stand-in for a channel type that keeps an alert open until it is told the alert ended: an on-call pager.

    from tests.kit.pager import pager_fixture   the fixture ``pager``: one such channel, on, in the test's tenant
    ... an agent raises an alert, which the real ``notification_service.send_alert`` hands to every channel ...
    pager.events                                each alert event it took, in order
    pager.open                                  what is open there, by key
    pager.messages                              plain messages it was handed: it should never be

Its dispatcher sets ``takes_events``, so the app sends it alert events (platform/alert_events.py) in place of the
words. Everything up to its last step is the app's own.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING

import pytest

from agenttel_server.data.storage import storage
from agenttel_server.models.notification import NotificationChannel
from agenttel_server.platform.dispatchers.base import BaseDispatcher, DeliveryOutcome
from agenttel_server.platform.notifications import notification_service

if TYPE_CHECKING:
    from agenttel_server.platform.alert_events import AlertEvent

CHANNEL_TYPE = "pager"


class Pager(BaseDispatcher):
    """A channel type that keeps an alert open, by key, until a resolve: each event it took, and what is open."""

    takes_events = True

    def __init__(self) -> None:
        self.channel_id = ""
        self.events: list[AlertEvent] = []
        self.open: dict[str, AlertEvent] = {}
        self.opened = 0
        self.messages = 0
        self.tries = 0
        self.down = False

    async def dispatch(self, channel, recipient, subject, body) -> bool:
        """A plain message, which should never come: counted, and as a try, so a test sees it."""
        self.messages += 1
        self.tries += 1
        return True

    async def deliver_event(self, channel, event) -> DeliveryOutcome:
        self.tries += 1
        if self.down:
            return DeliveryOutcome(delivered=False, problem="unreachable")
        self.events.append(event)
        if event.action == "resolve":
            self.open.pop(event.dedup_key, None)
        else:
            self.opened += event.dedup_key not in self.open
            self.open[event.dedup_key] = event
        return DeliveryOutcome(delivered=True)

    def of(self, action: str) -> list[AlertEvent]:
        return [event for event in self.events if event.action == action]


@pytest.fixture(name="pager")
async def pager_fixture(monkeypatch) -> AsyncIterator[Pager]:
    """One such channel, on, in the test's tenant, of a type registered for this test alone."""
    stand_in = Pager()
    monkeypatch.setitem(notification_service._dispatchers, CHANNEL_TYPE, stand_in)
    stand_in.channel_id = f"{CHANNEL_TYPE}-{uuid.uuid4().hex[:6]}"
    await storage.save_channel(NotificationChannel(id=stand_in.channel_id, channel_type=CHANNEL_TYPE, config={}))
    yield stand_in
    await notification_service.stop_background_sends(grace_seconds=0)
