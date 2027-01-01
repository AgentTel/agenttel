"""A notification's text goes through storable_text: half a surrogate pair is U+FFFD, a whole pair held as two
code points is its character, in what the channel is handed and in the record kept."""

from __future__ import annotations

import uuid

import pytest

from agenttel_server.core.notifications import notification_service
from agenttel_server.data.storage import storage
from agenttel_server.models.notification import NotificationChannel
from tests.test_digest_truth import no_wait  # noqa: F401 - a fixture: tries aren't waited for


@pytest.fixture(autouse=True)
def _this_tests_tenant_is_the_installs(install_tenant):
    pass


async def test_a_notification_keeps_half_a_pair_as_the_replacement_character_and_a_whole_pair_as_its_character(
    relay, no_wait, monkeypatch,  # noqa: F811 - the fixture imported above
):
    handed: list[tuple[str, str, str]] = []
    dispatch = notification_service._dispatch_until

    async def spy(ends_at, channel, recipient, subject, body, **check):
        handed.append((recipient, subject, body))
        return await dispatch(ends_at, channel, recipient, subject, body, **check)

    monkeypatch.setattr(notification_service, "_dispatch_until", spy)
    await storage.save_channel(NotificationChannel(id=str(uuid.uuid4()), channel_type="email", config={"to": "a@example.com"}))

    record = await notification_service.send("email", "ops-team", "Half \ud800 pair", "Whole \ud83d\ude00 pair\x00")

    assert record.status == "sent"
    assert handed == [("ops-team", "Half \ufffd pair", "Whole \U0001f600 pair")]
    (saved,) = [one for one in await storage.list_notifications(limit=50) if one.id == record.id]
    assert (saved.subject, saved.body) == ("Half \ufffd pair", "Whole \U0001f600 pair")
    assert len(relay.delivered) == 1
