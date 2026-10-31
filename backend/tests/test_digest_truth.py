"""What POST /api/digest/send says is what happened: a recipient counts once an email record reached sent.

    no email channel ───────▶ recorded in the inbox: not delivered, status "generated"
    one good, one bad ──────▶ delivered: it counts, and the record is sent
    two good ───────────────▶ one copy: each recipient once per request
    one recipient raises ───▶ the rest still go
"""

from __future__ import annotations

import asyncio
import re
import socket
import threading
import uuid
from email import message_from_string
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from agenttel_server.api import digest as digest_module
from agenttel_server.config import settings
from agenttel_server.core.notifications import notification_service
from agenttel_server.data.storage import storage
from agenttel_server.models.notification import NotificationChannel, NotificationRecord
from agenttel_server.platform import destinations
from agenttel_server.platform.destinations import _LOOKUP_TIMEOUT_SECONDS
from agenttel_server.platform.dispatchers import base as dispatchers_base
from agenttel_server.platform.dispatchers import email as email_module
from agenttel_server.platform.dispatchers.base import DeliveryOutcome
from agenttel_server.platform.dispatchers.email import (
    _SMTP_TIMEOUT_SECONDS,
    _TRY_DEADLINE_SECONDS,
    EmailDispatcher,
)

CORE = "/api/notifications/channels"
SEND = "/api/digest/send"


@pytest.fixture(autouse=True)
def _this_tests_tenant_is_the_installs(install_tenant):
    pass


@pytest.fixture
def no_wait(monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr(dispatchers_base.asyncio, "sleep", sleep)
    return sleep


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


# --- a mail server that stays silent ------------------------------------------------------


class _Silent:
    """Accepts a connection and never answers."""

    def __init__(self) -> None:
        self._sock = socket.create_server(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self._held: list[socket.socket] = []
        self.accepted = 0
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        while True:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            self.accepted += 1
            self._held.append(conn)

    def stop(self) -> None:
        self._sock.close()
        for conn in self._held:
            conn.close()


@pytest.fixture
def silent_server(monkeypatch, no_mail_settings, no_wait):
    server = _Silent()
    monkeypatch.setattr(email_module, "_SMTP_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(settings, "notify_allowed_private_destinations", "127.0.0.1")
    destinations._parse_allowlist.cache_clear()
    yield server
    server.stop()
    destinations._parse_allowlist.cache_clear()


def _silent_config(server: _Silent) -> dict:
    return {"smtp_host": "127.0.0.1", "smtp_port": server.port, "use_tls": False, "to": "x@example.com"}


async def test_a_silent_mail_server_stops_the_digest_after_the_first_recipient(client, silent_server):
    await client.post(CORE, json={"channel_type": "email", "config": _silent_config(silent_server)})
    recipients = [f"r{i}@example.com" for i in range(5)]

    answer = await client.post(SEND, json={"recipients": recipients})

    assert answer.status_code == 200, answer.text
    data = answer.json()["data"]
    assert (data["status"], data["recipients_count"], data["requested_count"], data["not_tried_count"]) == ("generated", 0, 5, 4)
    assert data["message"] == "The mail server didn't answer in time, so 4 of 5 recipients weren't tried"
    assert silent_server.accepted == 3  # the first recipient's own tries, and no more


async def test_another_channel_still_serves_the_rest_when_one_goes_silent(client, relay, silent_server):
    await client.post(CORE, json={"channel_type": "email", "config": _silent_config(silent_server)})
    await client.post(CORE, json={"channel_type": "email", "config": {"to": "x@example.com"}})
    recipients = ["a@example.com", "b@example.com", "c@example.com"]

    answer = await client.post(SEND, json={"recipients": recipients})

    data = answer.json()["data"]
    assert (data["status"], data["recipients_count"], data["requested_count"], data["not_tried_count"]) == ("sent", 3, 3, 0)
    assert data["message"] is None
    assert silent_server.accepted == 3  # given up on after the first recipient
    assert len(relay.delivered) == 3


async def test_a_refused_recipient_isnt_a_reason_to_stop(client, relay, no_wait):
    await client.post(CORE, json={"channel_type": "email", "config": {"to": "x@example.com"}})

    answer = await client.post(SEND, json={"recipients": ["a@example.com", "b@example.com"]})

    data = answer.json()["data"]
    assert (data["status"], data["recipients_count"], data["requested_count"], data["not_tried_count"], data["message"]) == ("sent", 2, 2, 0, None)


async def test_the_answer_says_how_many_of_the_recipients_it_reached(client, monkeypatch):
    records = iter([_record("email", "sent"), _record("email", "failed")])
    monkeypatch.setattr(notification_service, "send", AsyncMock(side_effect=lambda **kwargs: next(records)))

    answer = await client.post(SEND, json={"recipients": ["a@example.com", "b@example.com"]})

    data = answer.json()["data"]
    assert (data["status"], data["recipients_count"], data["requested_count"], data["not_tried_count"]) == ("sent", 1, 2, 0)
    assert data["message"] == "Delivered to 1 of 2 recipients"


async def test_no_recipients_says_nothing_was_sent(client):
    data = (await client.post(SEND)).json()["data"]
    assert (data["status"], data["recipients_count"], data["requested_count"], data["not_tried_count"]) == ("generated", 0, 0, 0)
    assert data["message"] == "No recipients were given, so nothing was sent"


async def test_no_email_channel_says_nothing_was_sent(client, relay):
    data = (await client.post(SEND, json={"recipients": ["a@example.com"]})).json()["data"]
    assert data["message"] == "Delivered to 0 of 1 recipients: No email channel is set up"


async def test_a_silent_mail_server_is_a_timeout_in_a_test_too(client, silent_server):
    saved = await client.post(CORE, json={"channel_type": "email", "config": _silent_config(silent_server)})
    answer = await client.post(f"{CORE}/{saved.json()['data']['id']}/test")
    assert answer.json()["data"]["delivered"] is False
    assert answer.json()["data"]["message"] == "The mail server didn't answer in time"


# --- what isn't a delivery failure ----------------------------------------------------------


@pytest.mark.parametrize(("subject", "sent_as"), [
    ("x\r\nBcc: e@x.com", "x Bcc: e@x.com"), ("x\r\n\r\nInjected body", "x Injected body"), ("x\nX-Foo bar", "x X-Foo bar"),
    ("x y z\x0bw\x0cv\x85u", "x y z w v u"), ("\r\nx\r\n", "x"),
], ids=repr)
async def test_a_subjects_line_breaks_collapse_and_the_alert_goes(relay, no_wait, subject, sent_as):
    await storage.save_channel(NotificationChannel(id=str(uuid.uuid4()), channel_type="email", config={"to": "a@example.com"}))

    record = await notification_service.send("email", "ops-team", subject, "B")

    assert record.status == "sent"
    no_wait.assert_not_awaited()
    message = message_from_string(relay.delivered[0].replace("\r\n", "\n"))
    assert message["Subject"] == sent_as
    assert message["Bcc"] is None and message["X-Foo"] is None


@pytest.mark.parametrize(("subject", "body"), [("\ud800 lone", "B"), ("S", "\ud800 lone"), ("a\x00b", "c\x00d")], ids=repr)
async def test_text_postgres_cant_hold_doesnt_raise_out_of_send(relay, no_wait, subject, body):
    await storage.save_channel(NotificationChannel(id=str(uuid.uuid4()), channel_type="email", config={"to": "a@example.com"}))

    record = await notification_service.send("email", "ops-team", subject, body)

    assert record.status == "sent"
    saved = await storage.list_notifications(limit=50)
    assert next(one for one in saved if one.id == record.id).status == "sent"
    no_wait.assert_not_awaited()
    assert len(relay.delivered) == 1


@pytest.mark.parametrize(("subject", "body"), [("\ud800 lone", "B"), ("S", "\ud800 lone")], ids=repr)
async def test_a_message_that_cant_be_built_isnt_retried(relay, no_wait, subject, body):
    """The dispatcher on its own, for a caller that didn't go through send()."""
    channel = NotificationChannel(id="c1", channel_type="email", config={"to": "a@example.com"})

    outcome = await EmailDispatcher().deliver_with_retry(channel, "ops-team", subject, body)

    assert (outcome.delivered, outcome.problem) == (False, "bad_message")
    no_wait.assert_not_awaited()
    assert relay.envelope == []


async def test_a_channel_with_no_address_isnt_retried(no_wait, relay):
    outcome = await EmailDispatcher().deliver_with_retry(NotificationChannel(id="c1", channel_type="email", config={}), "ops-team", "S", "B")
    assert outcome.problem == "no_target"
    no_wait.assert_not_awaited()


# --- what the proxy has to wait for ---------------------------------------------------------


async def test_past_the_budget_a_recipient_doesnt_start_another_channel(client, monkeypatch):
    """The budget is checked between recipients, so one recipient can run past it, but only by the channel it is on."""
    for _ in range(3):
        await storage.save_channel(NotificationChannel(id=str(uuid.uuid4()), channel_type="email", config={"to": "x@example.com"}))
    monkeypatch.setattr(digest_module, "_TIME_BUDGET_SECONDS", 0.05)
    tried: list[str] = []

    async def stalls(channel, recipient, subject, body):
        tried.append(channel.id)
        await asyncio.sleep(0.1)
        return DeliveryOutcome(delivered=False, problem="timeout")

    monkeypatch.setattr(notification_service, "_dispatch", stalls)

    answer = await client.post(SEND, json={"recipients": ["a@example.com", "b@example.com"]})

    assert len(tried) == 1
    data = answer.json()["data"]
    assert (data["recipients_count"], data["requested_count"], data["not_tried_count"]) == (0, 2, 1)
    assert data["message"] == "Sending took too long, so 1 of 2 recipients weren't tried"


def _digest_location() -> str:
    conf = (Path(__file__).parents[2] / "frontend" / "nginx.conf").read_text()
    match = re.search(r"location = /api/digest/send \{(.*?)\n    \}", conf, re.DOTALL)
    assert match, "POST /api/digest/send needs its own location: nginx's 60 s default is under what it can take"
    return match[1]


def test_nginx_waits_longer_than_a_digest_can_take():
    """Two minutes, then the one channel being tried: three tries, each held to a try's own limit, whatever the server sends.

    A digest sends to one address per try, each one plain and without a comma (``DigestSendBody``), so its limit is the
    limit for one address. What a limit adds for more addresses (``_try_limit_seconds``) never reaches this route.
    """
    timeout = re.search(r"proxy_read_timeout (\d+)s;", _digest_location())
    assert timeout
    assert email_module._try_limit_seconds(1) == _TRY_DEADLINE_SECONDS
    steps = 17  # connect, banner, EHLO, STARTTLS, TLS, EHLO, AUTH and a login's challenges, MAIL, one RCPT, DATA, the body, QUIT
    slowest_working_try = _LOOKUP_TIMEOUT_SECONDS + steps * _SMTP_TIMEOUT_SECONDS
    assert slowest_working_try <= _TRY_DEADLINE_SECONDS  # each step just inside the socket timeout: a working server isn't cut
    between_tries = 1 + 2
    assert int(timeout[1]) > digest_module._TIME_BUDGET_SECONDS + 3 * _TRY_DEADLINE_SECONDS + between_tries


async def test_a_digest_sends_one_address_per_try_whatever_the_channel_lists(client, monkeypatch):
    """What the bound above stands on: the address the digest names, not a channel's list, and only one in it."""
    tries: list[int] = []
    limit = email_module._try_limit_seconds

    def counting(addresses: int) -> float:
        tries.append(addresses)
        return limit(addresses)

    monkeypatch.setattr(email_module, "_try_limit_seconds", counting)
    channel = NotificationChannel(id=str(uuid.uuid4()), channel_type="email", config={
        "smtp_host": "127.0.0.1", "smtp_port": 1, "use_tls": False, "to": [f"u{number}@example.com" for number in range(25)],
    })
    await storage.save_channel(channel)
    monkeypatch.setattr(settings, "notify_allowed_private_destinations", "127.0.0.1")
    destinations._parse_allowlist.cache_clear()
    monkeypatch.setattr(dispatchers_base.asyncio, "sleep", AsyncMock())
    try:
        answer = await client.post(SEND, json={"recipients": ["a@example.com", "b@example.com"]})
    finally:
        destinations._parse_allowlist.cache_clear()

    assert answer.status_code == 200
    assert tries and set(tries) == {1}


async def test_a_digest_recipient_cant_name_several_addresses(client):
    answer = await client.post(SEND, json={"recipients": ["a@example.com, b@example.com"]})

    assert answer.status_code == 422


def test_the_digests_location_proxies_as_the_rest_of_the_api_does():
    location = _digest_location()
    conf = (Path(__file__).parents[2] / "frontend" / "nginx.conf").read_text()
    api = re.search(r"location /api/ \{(.*?)\n    \}", conf, re.DOTALL)
    assert api
    for line in api[1].strip().splitlines():
        assert line.strip() in location
