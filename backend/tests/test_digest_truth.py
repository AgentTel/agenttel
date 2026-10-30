"""What POST /api/digest/send says is what happened: a recipient counts once an email record reached sent.

    no email channel ───────▶ recorded in the inbox: not delivered, status "generated"
    one good, one bad ──────▶ delivered: it counts, and the record is sent
    two good ───────────────▶ one copy: each recipient once per request
    one recipient raises ───▶ the rest still go
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock

import pytest

from agenttel_server.core.notifications import notification_service
from agenttel_server.models.notification import NotificationRecord
from agenttel_server.platform.dispatchers import base as dispatchers_base

CORE = "/api/notifications/channels"
SEND = "/api/digest/send"


@pytest.fixture(autouse=True)
def _this_tests_tenant_is_the_installs(install_tenant):
    pass


@pytest.fixture
def no_wait(monkeypatch):
    monkeypatch.setattr(dispatchers_base.asyncio, "sleep", AsyncMock())


def _record(channel_type: str, status: str) -> NotificationRecord:
    return NotificationRecord(
        id=str(uuid.uuid4()), channel_type=channel_type, recipient="a@example.com", subject="S", body="B", status=status,
    )


async def test_with_no_email_channel_nothing_was_delivered(client, relay):
    answer = await client.post(SEND, json={"recipients": ["a@example.com", "b@example.com"]})
    assert answer.status_code == 200
    assert (answer.json()["data"]["status"], answer.json()["data"]["recipients_count"]) == ("generated", 0)
    assert relay.envelope == []


async def test_with_only_a_slack_channel_nothing_was_delivered_by_email(client, monkeypatch):
    """No email channel: the service records it in the inbox, as sent."""
    monkeypatch.setattr(notification_service, "send", AsyncMock(return_value=_record("in_app", "sent")))
    answer = await client.post(SEND, json={"recipients": ["a@example.com"]})
    assert (answer.json()["data"]["status"], answer.json()["data"]["recipients_count"]) == ("generated", 0)


async def test_one_good_channel_and_one_bad_delivers_and_counts(client, relay, no_wait):
    await client.post(CORE, json={"channel_type": "email", "config": {"smtp_host": "nosuch.example.com", "to": "x@example.com"}})
    await client.post(CORE, json={"channel_type": "email", "config": {"to": "x@example.com"}})

    answer = await client.post(SEND, json={"recipients": ["a@example.com"]})

    assert (answer.json()["data"]["status"], answer.json()["data"]["recipients_count"]) == ("sent", 1)
    assert len(relay.delivered) == 1


async def test_two_good_channels_send_one_copy(client, relay, monkeypatch):
    """Both channels send through the server's mail server: one copy per recipient per request."""
    await client.post(CORE, json={"channel_type": "email", "config": {"to": "x@example.com"}})
    await client.post(CORE, json={"channel_type": "email", "config": {"address": "y@example.com"}})

    answer = await client.post(SEND, json={"recipients": ["a@example.com", "b@example.com"]})

    assert (answer.json()["data"]["status"], answer.json()["data"]["recipients_count"]) == ("sent", 2)
    assert len(relay.delivered) == 2


async def test_a_recipient_named_twice_gets_one_copy(client, relay):
    await client.post(CORE, json={"channel_type": "email", "config": {"to": "x@example.com"}})
    answer = await client.post(SEND, json={"recipients": ["a@example.com", "a@example.com"]})
    assert answer.json()["data"]["recipients_count"] == 1
    assert len(relay.delivered) == 1


async def test_one_recipient_failing_doesnt_stop_the_rest(client, monkeypatch):
    send = AsyncMock(side_effect=[_record("email", "sent"), RuntimeError("boom"), _record("email", "sent")])
    monkeypatch.setattr(notification_service, "send", send)
    answer = await client.post(SEND, json={"recipients": ["a@example.com", "b@example.com", "c@example.com"]})
    assert answer.status_code == 200
    assert (answer.json()["data"]["status"], answer.json()["data"]["recipients_count"]) == ("sent", 2)
    assert send.await_count == 3


async def test_a_failure_doesnt_log_its_text(client, monkeypatch, caplog):
    monkeypatch.setattr(notification_service, "send", AsyncMock(side_effect=RuntimeError("the server's password-value")))
    with caplog.at_level("DEBUG"):
        await client.post(SEND, json={"recipients": ["a@example.com"]})
    assert "password-value" not in caplog.text


@pytest.mark.parametrize(("count", "status"), [(50, 200), (51, 422)])
async def test_the_list_is_capped_at_50(client, monkeypatch, count, status):
    send = AsyncMock(return_value=_record("email", "sent"))
    monkeypatch.setattr(notification_service, "send", send)
    answer = await client.post(SEND, json={"recipients": [f"r{i}@example.com" for i in range(count)]})
    assert answer.status_code == status
    assert send.await_count == (count if status == 200 else 0)
