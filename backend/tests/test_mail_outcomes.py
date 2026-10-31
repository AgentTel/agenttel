"""What a send says it did is what the mail server did, and one bad address doesn't cost the rest.

    a recipient refused, the others taken ──▶ the sentence and the record say so
    a stall on one recipient ───────────────▶ the others still go; two in a row gives up on the channel
    no answer at all, or a lookup that hangs ▶ gives up after the first recipient, and says why
    a QUIT answered oddly ──────────────────▶ what was handed over stays delivered, once
    nothing tried, or a record that can't be saved ▶ neither changes what happened

The mail server here is a real socket on loopback.
"""

from __future__ import annotations

import socket
import threading
import time
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest

from agenttel_server.api import digest as digest_module
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.models.notification import NotificationChannel
from agenttel_server.platform import destinations
from agenttel_server.platform import notifications as notifications_module
from agenttel_server.platform.channel_secrets import (
    ANOTHER_DOMAIN_MESSAGE,
    clean_sender,
    distinct_addresses,
    tidy_address,
)
from agenttel_server.platform.dispatchers import base as dispatchers_base
from agenttel_server.platform.dispatchers import email as email_module
from agenttel_server.platform.notifications import notification_service

CORE = "/api/notifications/channels"
SEND = "/api/digest/send"


class _Smtp:
    """Enough ESMTP to answer differently per recipient and stage. What it holds is what it was really given."""

    def __init__(self, *, stall=(), refuse=(), quit_code=221) -> None:
        self._sock = socket.create_server(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self.stall, self.refuse, self.quit_code = set(stall), set(refuse), quit_code
        self.stall_seconds = 1.0
        self.delivered: list[list[str]] = []
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        while True:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            threading.Thread(target=self._session, args=(conn,), daemon=True).start()

    def _session(self, conn: socket.socket) -> None:
        try:
            reader = conn.makefile("rb")
            conn.sendall(b"220 fake\r\n")
            recipients: list[str] = []
            while raw := reader.readline():
                line = raw.decode(errors="replace").strip()
                verb = line.split(" ")[0].upper()
                if verb == "RCPT":
                    address = line.split("<")[1].split(">")[0]
                    if address in self.stall:
                        time.sleep(self.stall_seconds)
                        return
                    if address in self.refuse:
                        conn.sendall(b"550 no such user\r\n")
                        continue
                    recipients.append(address)
                    conn.sendall(b"250 ok\r\n")
                elif verb == "MAIL":
                    recipients = []
                    conn.sendall(b"250 ok\r\n")
                elif verb == "DATA":
                    conn.sendall(b"354 go\r\n")
                    while (body := reader.readline()) and body != b".\r\n":
                        pass
                    self.delivered.append(list(recipients))
                    conn.sendall(b"250 queued\r\n")
                elif verb == "QUIT":
                    conn.sendall(f"{self.quit_code} bye\r\n".encode())
                    return
                elif verb in ("EHLO", "HELO", "RSET"):
                    conn.sendall(b"250 fake\r\n")
                else:
                    conn.sendall(b"500 what\r\n")
        except OSError:
            pass
        finally:
            conn.close()

    def stop(self) -> None:
        self._sock.close()


@pytest.fixture
def mail(monkeypatch, no_mail_settings):
    monkeypatch.setattr(settings, "notify_allowed_private_destinations", "127.0.0.1")
    destinations._parse_allowlist.cache_clear()
    monkeypatch.setattr(dispatchers_base.asyncio, "sleep", AsyncMock())
    servers: list[_Smtp] = []

    def start(**behaviour) -> _Smtp:
        server = _Smtp(**behaviour)
        servers.append(server)
        return server

    yield start
    for server in servers:
        server.stop()
    destinations._parse_allowlist.cache_clear()


def _config(server: _Smtp, **more) -> dict:
    return {"smtp_host": "127.0.0.1", "smtp_port": server.port, "use_tls": False, **more}


async def _row(config: dict) -> str:
    channel_id = str(uuid.uuid4())
    await storage.save_channel(NotificationChannel(id=channel_id, channel_type="email", config=config))
    return channel_id


# --- a recipient the server refuses ---------------------------------------------------------


async def test_an_agents_send_doesnt_claim_an_address_the_server_refused(mail):
    server = mail(refuse=["gone@example.com"])
    await _row(_config(server, recipients=["ok@example.com", "gone@example.com"]))

    record = await notification_service.send("email", "ops-team", "S", "B")

    assert server.delivered == [["ok@example.com"]]
    assert record.status == "sent"
    assert record.note == "The mail server refused 1 address on this channel"


async def test_a_tests_sentence_names_only_who_got_it(client, mail):
    server = mail(refuse=["gone@example.com"])
    channel_id = await _row(_config(server, to="ok@example.com,gone@example.com"))

    answer = await client.post(f"{CORE}/{channel_id}/test")

    assert answer.json()["data"]["delivered"] is True
    assert answer.json()["data"]["message"] == "Delivered to ok@example.com (1 address refused by the mail server)"
    assert server.delivered == [["ok@example.com"]]


async def test_every_address_refused_isnt_a_delivery(client, mail):
    server = mail(refuse=["gone@example.com"])
    channel_id = await _row(_config(server, to="gone@example.com"))

    answer = await client.post(f"{CORE}/{channel_id}/test")

    assert answer.json()["data"]["delivered"] is False
    assert server.delivered == []


# --- a stall on one recipient ---------------------------------------------------------------


@pytest.fixture
def short_wait(monkeypatch):
    monkeypatch.setattr(email_module, "_SMTP_TIMEOUT_SECONDS", 0.2)


@pytest.mark.parametrize("recipients", [
    ["tarpit@example.com", "good1@example.com", "good2@example.com"],
    ["good1@example.com", "tarpit@example.com", "good2@example.com"],
], ids=["first", "middle"])
async def test_one_stalled_recipient_doesnt_stop_the_others(client, mail, short_wait, recipients):
    server = mail(stall=["tarpit@example.com"])
    await client.post(CORE, json={"channel_type": "email", "config": _config(server, to="x@example.com")})

    data = (await client.post(SEND, json={"recipients": recipients})).json()["data"]

    assert (data["status"], data["recipients_count"], data["not_tried_count"]) == ("sent", 2, 0)
    assert data["message"] == "Delivered to 2 of 3 recipients"
    assert sorted(one[0] for one in server.delivered) == ["good1@example.com", "good2@example.com"]


async def test_two_stalled_recipients_in_a_row_give_up_on_the_channel(client, mail, short_wait):
    server = mail(stall=["t1@example.com", "t2@example.com"])
    await client.post(CORE, json={"channel_type": "email", "config": _config(server, to="x@example.com")})

    data = (await client.post(SEND, json={"recipients": ["t1@example.com", "t2@example.com", "good@example.com"]})).json()["data"]

    assert (data["status"], data["recipients_count"], data["not_tried_count"]) == ("generated", 0, 1)
    assert data["message"] == "The mail server didn't answer in time, so 1 of 3 recipients weren't tried"
    assert server.delivered == []


# --- other kinds of silence -----------------------------------------------------------------


async def test_a_lookup_that_hangs_gives_up_after_the_first_recipient(client, mail, monkeypatch):
    calls: list[str] = []

    def hangs(host: str) -> list[str]:
        calls.append(host)
        raise destinations.LookupTimedOutError(host)

    monkeypatch.setattr(destinations, "within_lookup_limit", lambda _lookup, host: hangs(host))
    monkeypatch.setattr(email_module, "within_lookup_limit", lambda _lookup, host: hangs(host))
    await client.post(CORE, json={"channel_type": "email", "config": {"smtp_host": "hangs.example.com", "use_tls": False, "to": "x@example.com"}})

    data = (await client.post(SEND, json={"recipients": ["a@example.com", "b@example.com"]})).json()["data"]

    assert (data["recipients_count"], data["not_tried_count"]) == (0, 1)
    assert data["message"] == "Couldn't deliver to this destination, so 1 of 2 recipients weren't tried"
    assert len(calls) == 3  # the first recipient's tries, and no more


async def test_a_lookup_past_the_limit_is_told_apart_from_a_name_that_doesnt_resolve(monkeypatch):
    monkeypatch.setattr(destinations, "_LOOKUP_TIMEOUT_SECONDS", 0.01)
    gate = threading.Event()

    def hangs(_host: str) -> list[str]:
        gate.wait(2)
        return []

    with pytest.raises(destinations.LookupTimedOutError):
        destinations.within_lookup_limit(hangs, "slow.example.com")
    gate.set()


async def test_a_refused_connection_gives_up_after_the_first_recipient(client, mail, monkeypatch):
    server = mail()
    port = server.port
    server.stop()
    await client.post(CORE, json={"channel_type": "email", "config": {"smtp_host": "127.0.0.1", "smtp_port": port, "use_tls": False, "to": "x@example.com"}})
    connects: list[object] = []
    real = socket.create_connection

    def counted(address, *args, **kwargs):
        connects.append(address)
        return real(address, *args, **kwargs)

    monkeypatch.setattr(email_module.socket, "create_connection", counted)

    data = (await client.post(SEND, json={"recipients": ["a@example.com", "b@example.com", "c@example.com"]})).json()["data"]

    assert (data["recipients_count"], data["not_tried_count"]) == (0, 2)
    assert len(connects) == 3
    assert "weren't tried" in data["message"]


async def test_nothing_delivered_says_why(client, relay, install_tenant):
    await client.post(CORE, json={"channel_type": "email", "config": {"smtp_host": "127.0.0.1", "to": "x@example.com"}})
    data = (await client.post(SEND, json={"recipients": ["a@example.com"]})).json()["data"]
    assert data["recipients_count"] == 0
    assert data["message"].startswith("Delivered to 0 of 1 recipients: ")


async def test_no_email_channel_says_why(client, relay):
    data = (await client.post(SEND, json={"recipients": ["a@example.com"]})).json()["data"]
    assert data["message"] == "Delivered to 0 of 1 recipients: No email channel is set up"


async def test_a_digest_stops_when_its_time_is_up(client, mail, monkeypatch):
    server = mail()
    await client.post(CORE, json={"channel_type": "email", "config": _config(server, to="x@example.com")})
    monkeypatch.setattr(digest_module, "_TIME_BUDGET_SECONDS", 0.0)

    data = (await client.post(SEND, json={"recipients": ["a@example.com", "b@example.com"]})).json()["data"]

    assert (data["status"], data["recipients_count"], data["not_tried_count"]) == ("generated", 0, 2)
    assert data["message"] == "Sending took too long, so 2 of 2 recipients weren't tried"
    assert server.delivered == []


# --- after the mail was handed over ---------------------------------------------------------


@pytest.mark.parametrize("quit_code", [250, 421, 500])
async def test_an_odd_answer_to_quit_doesnt_undo_a_delivery(client, mail, quit_code):
    server = mail(quit_code=quit_code)
    await client.post(CORE, json={"channel_type": "email", "config": _config(server, to="x@example.com")})

    data = (await client.post(SEND, json={"recipients": ["a@example.com"]})).json()["data"]

    assert (data["status"], data["recipients_count"], data["message"]) == ("sent", 1, None)
    assert server.delivered == [["a@example.com"]]


async def test_every_channel_given_up_on_isnt_recorded_as_sent(mail):
    server = mail()
    channel_id = await _row(_config(server, to="x@example.com"))
    given_up = notifications_module.GivenUp()
    given_up.channels.add(channel_id)

    record = await notification_service.send("email", "a@example.com", "S", "B", once=True, given_up=given_up)

    assert record.status == "failed"
    assert record.error
    assert server.delivered == []


async def test_a_record_that_cant_be_saved_doesnt_undo_a_delivery(client, mail, monkeypatch, caplog):
    server = mail()
    await client.post(CORE, json={"channel_type": "email", "config": _config(server, to="x@example.com")})
    monkeypatch.setattr(storage, "save_notification", AsyncMock(side_effect=RuntimeError("the row's text")))

    data = (await client.post(SEND, json={"recipients": ["a@example.com", "b@example.com"]})).json()["data"]

    assert (data["status"], data["recipients_count"], data["message"]) == ("sent", 2, None)
    assert len(server.delivered) == 2
    assert "the row's text" not in caplog.text


async def test_an_inbox_record_that_cant_be_saved_isnt_delivered(monkeypatch):
    """The record is the delivery there."""
    monkeypatch.setattr(storage, "save_notification", AsyncMock(side_effect=RuntimeError("no database")))
    with pytest.raises(RuntimeError):
        await notification_service.send("in_app", "a", "S", "B")


# --- addresses ------------------------------------------------------------------------------


async def test_case_variants_of_one_address_get_one_copy(client, mail):
    server = mail()
    await client.post(CORE, json={"channel_type": "email", "config": _config(server, to="x@example.com")})

    data = (await client.post(SEND, json={"recipients": ["A@example.com", "a@example.com", "a@EXAMPLE.com"]})).json()["data"]

    assert (data["recipients_count"], data["requested_count"]) == (1, 1)
    assert server.delivered == [["A@example.com"]]


def test_distinct_addresses_keeps_the_first_form_and_the_order():
    assert distinct_addresses(["b@x.com", "A@x.com", "B@X.com", "a@x.com"]) == ["b@x.com", "A@x.com"]


async def test_a_channels_case_variants_get_one_copy_and_arent_left_out(mail):
    server = mail()
    await _row(_config(server, recipients=["a@example.com", "A@EXAMPLE.com", "not one address"]))

    record = await notification_service.send("email", "ops-team", "S", "B")

    assert server.delivered == [["a@example.com"]]
    assert record.note == "1 address on this channel isn't one plain address and was left out"


@pytest.mark.parametrize("address", ["a@straße.de", "a@STRAẞE.de", "a@ςa.example", "a@x‍y.example", "a@x‌y.example"], ids=repr)
def test_a_domain_idna_would_rewrite_isnt_converted(address):
    assert tidy_address(address) == address  # left for is_plain_address to refuse


@pytest.mark.parametrize("address", ["a@straße.de", "a@ςa.example"], ids=repr)
async def test_a_rewritten_domain_is_refused_on_save_and_gets_no_mail(client, mail, address):
    server = mail()
    saved = await client.post(CORE, json={"channel_type": "email", "config": _config(server, to=address)})
    assert saved.status_code == 422, saved.text
    assert ANOTHER_DOMAIN_MESSAGE in saved.text

    channel_id = await _row(_config(server, to=address))
    answer = await client.post(f"{CORE}/{channel_id}/test")

    assert answer.json()["data"]["message"] == "This channel's address can't be used: save it again"
    assert server.delivered == []


async def test_a_digest_refuses_a_domain_it_would_rewrite(client, mail):
    answer = await client.post(SEND, json={"recipients": ["a@straße.de"]})
    assert answer.status_code == 422
    assert ANOTHER_DOMAIN_MESSAGE in answer.text


async def test_a_sender_with_a_domain_it_would_rewrite_says_why(client, mail):
    server = mail()
    answer = await client.post(CORE, json={"channel_type": "email", "config": _config(server, to="a@example.com", from_address="A <t@straße.de>")})
    assert answer.status_code == 422, answer.text
    assert ANOTHER_DOMAIN_MESSAGE in answer.text


def test_a_name_with_one_of_those_letters_is_fine():
    assert clean_sender("Straße <t@example.com>") is not None


@pytest.mark.parametrize("host", ["straße.de", "STRAẞE.de", "ςa.example", "x‍y.example"], ids=repr)
def test_a_mail_servers_name_isnt_rewritten_either(host):
    with pytest.raises(destinations.DestinationRefusedError):
        destinations.allowed_addresses(host)


OLDER_HOSTS = ["straße.example.com", "STRAẞE.example.com", " ςa.example ", "x\u200dy.example"]


@pytest.mark.parametrize("host", OLDER_HOSTS, ids=repr)
async def test_an_older_rows_mail_server_name_gets_the_sentence_that_says_what_to_type(client, mail, monkeypatch, host):
    """It isn't refused for where it is, and a save says so: a channel's own Test says the same, with no lookup."""
    monkeypatch.setattr(email_module, "allowed_addresses", MagicMock(side_effect=AssertionError("looked up")))
    channel_id = await _row({"smtp_host": host, "to": "a@example.com"})

    answer = await client.post(f"{CORE}/{channel_id}/test")

    assert answer.json()["data"] == {**answer.json()["data"], "delivered": False, "message": ANOTHER_DOMAIN_MESSAGE}


async def test_a_send_to_that_mail_server_stops_at_the_first_try(mail):
    channel = NotificationChannel(id=str(uuid.uuid4()), channel_type="email", config={"smtp_host": "straße.example.com", "to": "a@example.com"})
    outcome = await email_module.EmailDispatcher().deliver_with_retry(channel, "a@example.com", "s", "b")

    assert (outcome.delivered, outcome.problem) == (False, "another_domain")
    dispatchers_base.asyncio.sleep.assert_not_awaited()


async def test_a_digest_says_it_too(client, mail):
    await _row({"smtp_host": "straße.example.com", "to": "a@example.com"})

    data = (await client.post(SEND, json={"recipients": ["a@example.com"]})).json()["data"]

    assert (data["status"], data["recipients_count"]) == ("generated", 0)
    assert data["message"] == f"Delivered to 0 of 1 recipients: {ANOTHER_DOMAIN_MESSAGE}"


async def test_a_mail_server_name_with_none_of_those_letters_isnt_affected(client, mail):
    server = mail()
    channel_id = await _row(_config(server, to="a@example.com"))

    answer = await client.post(f"{CORE}/{channel_id}/test")

    assert answer.json()["data"]["message"] == "Delivered to a@example.com"


def test_a_unicode_domain_with_nothing_to_rewrite_still_converts():
    assert tidy_address("a@bücher.example") == "a@xn--bcher-kva.example"
