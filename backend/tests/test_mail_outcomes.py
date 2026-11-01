"""What a send says it did is what the mail server did, and one bad address doesn't cost the rest.

    a recipient refused, the others taken ──▶ the sentence and the record say so
    a stall on one recipient ───────────────▶ the others still go; two in a row gives up on the channel
    no answer at all, or a lookup that hangs ▶ gives up after the first recipient, and says why
    a reply that never ends ────────────────▶ a try's own limit ends it, and it is a timeout
    a reply too long to be one ─────────────▶ read no further: the connection is shut, and the sentence says why
    a QUIT answered oddly ──────────────────▶ what was handed over stays delivered, once
    nothing tried, or a record that can't be saved ▶ neither changes what happened

The mail server here is a real socket on loopback.
"""

from __future__ import annotations

import contextlib
import contextvars
import itertools
import socket
import ssl
import threading
import time
import tracemalloc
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
from agenttel_server.platform.dispatchers.base import DeliveryOutcome
from agenttel_server.platform.notifications import REPLY_TOO_LONG_MESSAGE, notification_service
from tests.test_channel_destinations import _certificate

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


# --- a mail server that keeps a reply going ---------------------------------------------------


class _Dripping(_Smtp):
    """Answers as ``_Smtp`` does until ``stage``, then sends reply lines one at a time, forever: each one resets a socket timeout."""

    def __init__(self, stage: str, tls: ssl.SSLContext | None = None) -> None:
        self.stage, self.tls = stage, tls
        self._dripping: list[socket.socket] = []
        self.lines_sent = 0
        super().__init__()

    def _drip(self, conn: socket.socket, line: bytes) -> None:
        self._dripping.append(conn)
        try:
            while True:
                conn.sendall(line)
                self.lines_sent += 1
                time.sleep(0.02)
        except OSError:
            pass

    def _session(self, conn: socket.socket) -> None:
        try:
            if self.stage == "banner":
                self._drip(conn, b"220-still here\r\n")
                return
            reader = conn.makefile("rb")
            conn.sendall(b"220 fake\r\n")
            while raw := reader.readline():
                verb = raw.decode(errors="replace").strip().split(" ")[0].upper()
                if verb == "STARTTLS":
                    conn.sendall(b"220 go ahead\r\n")
                    if self.tls is None:
                        conn.recv(5000)  # the client's hello
                        # A TLS record that says more is coming, then one byte at a time: a handshake that never finishes.
                        conn.sendall(b"\x16\x03\x03\x40\x00")
                        self._drip(conn, b"\x00")
                        return
                    wrapped = self.tls.wrap_socket(conn, server_side=True)
                    wrapped.makefile("rb").readline()  # the EHLO that follows STARTTLS
                    self._drip(wrapped, b"250-still here\r\n")
                    wrapped.close()
                    return
                if verb == self.stage:
                    self._drip(conn, b"250-still here\r\n")
                    return
                if verb == "EHLO":
                    conn.sendall(b"250-fake\r\n250 STARTTLS\r\n")
                elif verb == "DATA":
                    conn.sendall(b"354 go\r\n")
                    while (body := reader.readline()) and body != b".\r\n":
                        pass
                    conn.sendall(b"250 queued\r\n")
                else:
                    conn.sendall(b"250 ok\r\n")
        except OSError:
            pass
        finally:
            conn.close()

    def stop(self) -> None:
        super().stop()
        for conn in self._dripping:
            with contextlib.suppress(OSError):
                conn.shutdown(socket.SHUT_RDWR)


@pytest.fixture
def dripping(mail, monkeypatch):
    """A try's limit patched short. A reply line comes much more often than the socket timeout, so only the limit can end it."""
    monkeypatch.setattr(email_module, "_TRY_DEADLINE_SECONDS", 0.3)
    servers: list[_Dripping] = []

    def start(stage: str, tls: ssl.SSLContext | None = None) -> _Dripping:
        servers.append(_Dripping(stage, tls))
        return servers[-1]

    yield start
    for server in servers:
        server.stop()


def _one_try(config: dict, wait: float = 3.0) -> tuple[DeliveryOutcome | None, float]:
    """One try in a daemon thread, so a try that never ends fails this test and holds up nothing else."""
    channel = NotificationChannel(id=str(uuid.uuid4()), channel_type="email", config=config)
    results: list[DeliveryOutcome] = []
    context = contextvars.copy_context()
    thread = threading.Thread(
        target=lambda: results.append(context.run(email_module.EmailDispatcher()._send_sync, channel, "a@example.com", "s", "b")),
        daemon=True,
    )
    started = time.monotonic()
    thread.start()
    thread.join(wait)
    return (results[0] if results else None), time.monotonic() - started


@pytest.mark.parametrize(("stage", "use_tls", "before_any_recipient"), [
    ("banner", False, True),
    ("EHLO", False, True),
    ("MAIL", False, False),
    ("RCPT", False, False),
    ("DATA", False, False),
    ("STARTTLS", True, True),  # the socket a handshake reads from is no longer the one the connection opened
], ids=lambda value: str(value))
def test_a_reply_that_never_ends_cant_hold_a_try(dripping, stage, use_tls, before_any_recipient):
    server = dripping(stage)

    outcome, took = _one_try({"smtp_host": "127.0.0.1", "smtp_port": server.port, "use_tls": use_tls, "verify_ssl": False, "to": "a@example.com"})

    assert outcome is not None, f"the try was still running after {took:.1f} s, with {server.lines_sent} lines from the server"
    assert (outcome.delivered, outcome.problem, outcome.before_any_recipient) == (False, "timeout", before_any_recipient)
    assert took < 2
    assert server.delivered == []


def test_a_reply_that_never_ends_inside_tls_cant_hold_a_try(dripping, tmp_path):
    """STARTTLS swaps the socket smtplib reads from, and the one the connection opened on is detached by then."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(*_certificate(tmp_path, "mail.example.com"))
    server = dripping("after TLS", context)

    outcome, took = _one_try({"smtp_host": "127.0.0.1", "smtp_port": server.port, "use_tls": True, "verify_ssl": False, "to": "a@example.com"})

    assert outcome is not None, f"the try was still running after {took:.1f} s, with {server.lines_sent} lines from the server"
    assert (outcome.delivered, outcome.problem) == (False, "timeout")
    assert server.lines_sent > 0


def test_what_the_server_took_stays_delivered_when_only_its_goodbye_never_ends(dripping):
    server = dripping("QUIT")

    outcome, _ = _one_try({"smtp_host": "127.0.0.1", "smtp_port": server.port, "use_tls": False, "to": "a@example.com"})

    assert outcome is not None
    assert outcome.delivered is True
    assert outcome.sent_to == ("a@example.com",)


async def test_a_channels_test_says_the_server_didnt_answer(client, dripping):
    server = dripping("banner")
    channel_id = await _row({"smtp_host": "127.0.0.1", "smtp_port": server.port, "use_tls": False, "to": "a@example.com"})

    data = (await client.post(f"{CORE}/{channel_id}/test")).json()["data"]

    assert (data["delivered"], data["message"]) == (False, "The mail server didn't answer in time")


async def test_a_digest_ends_and_says_why(client, dripping):
    server = dripping("banner")
    await _row({"smtp_host": "127.0.0.1", "smtp_port": server.port, "use_tls": False, "to": "a@example.com"})

    data = (await client.post(SEND, json={"recipients": ["a@example.com", "b@example.com"]})).json()["data"]

    assert (data["status"], data["recipients_count"], data["not_tried_count"]) == ("generated", 0, 1)
    assert data["message"] == "The mail server didn't answer in time, so 1 of 2 recipients weren't tried"


class _Flooding(_Dripping):
    """Where ``_Dripping`` sends a line now and then, this sends long ones as fast as it can.

    It stops at ``_MOST_BYTES`` and waits, so a client with no cap holds that much and no more. Bytes the
    client never read can still be in the kernel's buffers, which is why the bound on ``bytes_sent`` is loose.
    """

    _MOST_BYTES = 128 * 1024 * 1024

    def __init__(self, stage: str, tls: ssl.SSLContext | None = None) -> None:
        self.bytes_sent = 0
        super().__init__(stage, tls)

    def _drip(self, conn: socket.socket, line: bytes) -> None:
        self._dripping.append(conn)
        flood = line[:4] + b"x" * 8000 + b"\r\n"
        try:
            while self.bytes_sent < self._MOST_BYTES:
                conn.sendall(flood)
                self.bytes_sent += len(flood)
            conn.recv(1)
        except OSError:
            pass


@pytest.fixture
def flooding(mail):
    """A flooding server, with a try's own limit left as it is: only the cap on a reply can end the try this soon."""
    servers: list[_Flooding] = []

    def start(stage: str, tls: ssl.SSLContext | None = None) -> _Flooding:
        servers.append(_Flooding(stage, tls))
        return servers[-1]

    yield start
    for server in servers:
        server.stop()


_NEVER_READ_MORE_THAN = 32 * 1024 * 1024  # the cap on a reply, and what the kernel can hold on loopback at most
_AT_ONCE = 8.0  # far under a try's limit, which is left at 175 s, and loose: a whole test run can pause for seconds


@pytest.mark.parametrize(("stage", "before_any_recipient"), [
    ("banner", True),
    ("EHLO", True),
    ("MAIL", False),
    ("RCPT", False),
    ("DATA", False),
], ids=lambda value: str(value))
def test_a_flood_of_reply_lines_ends_the_try_at_once(flooding, stage, before_any_recipient):
    server = flooding(stage)

    outcome, took = _one_try({"smtp_host": "127.0.0.1", "smtp_port": server.port, "use_tls": False, "to": "a@example.com"}, wait=_AT_ONCE)

    assert outcome is not None, f"the try was still running after {took:.1f} s, with {server.bytes_sent} bytes from the server"
    assert (outcome.delivered, outcome.problem, outcome.before_any_recipient) == (False, "reply_too_long", before_any_recipient)
    assert took < _AT_ONCE
    assert server.bytes_sent < _NEVER_READ_MORE_THAN


def test_a_flood_inside_tls_ends_the_try_at_once(flooding, tmp_path):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(*_certificate(tmp_path, "mail.example.com"))
    server = flooding("after TLS", context)

    outcome, took = _one_try({"smtp_host": "127.0.0.1", "smtp_port": server.port, "use_tls": True, "verify_ssl": False, "to": "a@example.com"}, wait=_AT_ONCE)

    assert outcome is not None, f"the try was still running after {took:.1f} s, with {server.bytes_sent} bytes from the server"
    assert (outcome.delivered, outcome.problem) == (False, "reply_too_long")
    assert took < _AT_ONCE
    assert server.bytes_sent < _NEVER_READ_MORE_THAN


def test_what_the_server_took_stays_delivered_when_only_its_goodbye_floods(flooding):
    server = flooding("QUIT")

    outcome, took = _one_try({"smtp_host": "127.0.0.1", "smtp_port": server.port, "use_tls": False, "to": "a@example.com"}, wait=_AT_ONCE)

    assert outcome is not None, f"the try was still running after {took:.1f} s, with {server.bytes_sent} bytes from the server"
    assert (outcome.delivered, outcome.sent_to) == (True, ("a@example.com",))
    assert took < _AT_ONCE


async def test_a_channels_test_says_the_servers_reply_was_too_long(client, flooding):
    server = flooding("EHLO")
    channel_id = await _row({"smtp_host": "127.0.0.1", "smtp_port": server.port, "use_tls": False, "to": "a@example.com"})

    started = time.monotonic()
    data = (await client.post(f"{CORE}/{channel_id}/test")).json()["data"]

    assert (data["delivered"], data["message"]) == (False, REPLY_TOO_LONG_MESSAGE)
    assert time.monotonic() - started < _AT_ONCE
    assert server.bytes_sent < _NEVER_READ_MORE_THAN


async def test_a_digest_gives_up_on_a_server_that_floods_and_says_why(client, flooding):
    server = flooding("banner")
    await _row({"smtp_host": "127.0.0.1", "smtp_port": server.port, "use_tls": False, "to": "a@example.com"})

    data = (await client.post(SEND, json={"recipients": ["a@example.com", "b@example.com"]})).json()["data"]

    assert (data["status"], data["recipients_count"], data["not_tried_count"]) == ("generated", 0, 1)
    assert data["message"] == f"{REPLY_TOO_LONG_MESSAGE}, so 1 of 2 recipients weren't tried"
    assert server.bytes_sent < _NEVER_READ_MORE_THAN


async def test_a_flood_costs_each_try_its_cap_and_no_more(flooding):
    """It stays a failure to deliver, so a send tries again: what bounds the whole send is that each try ends at once."""
    server = flooding("EHLO")
    channel = NotificationChannel(id=str(uuid.uuid4()), channel_type="email", config={
        "smtp_host": "127.0.0.1", "smtp_port": server.port, "use_tls": False, "to": "a@example.com",
    })

    started = time.monotonic()
    outcome = await email_module.EmailDispatcher().deliver_with_retry(channel, "a@example.com", "s", "b")

    assert (outcome.delivered, outcome.problem) == (False, "reply_too_long")
    assert time.monotonic() - started < 3 * _AT_ONCE
    assert server.bytes_sent < 3 * _NEVER_READ_MORE_THAN


class _ReplySocket:
    """What smtplib reads a reply from, counting what is read from it: ``lines`` comes round for as long as anyone reads."""

    def __init__(self, *lines: bytes) -> None:
        self._lines = itertools.cycle(lines)
        self.bytes_read = 0
        self.closed = False

    def makefile(self, _mode: str):
        return self

    def readline(self, size: int = -1) -> bytes:
        line = next(self._lines)[:size]
        self.bytes_read += len(line)
        return line

    def close(self) -> None:
        self.closed = True


def _smtp_reading(reply_socket: _ReplySocket) -> email_module.PinnedSMTP:
    smtp = email_module.PinnedSMTP.__new__(email_module.PinnedSMTP)
    smtp.sock = reply_socket
    return smtp


def test_one_reply_is_read_no_further_than_the_cap_and_the_connection_is_shut():
    line = b"250-" + b"x" * 8000 + b"\r\n"
    reply_socket = _ReplySocket(line)
    smtp = _smtp_reading(reply_socket)

    with pytest.raises(email_module._ReplyTooLongError):
        smtp.getreply()

    assert email_module._MAX_REPLY_BYTES <= reply_socket.bytes_read <= email_module._MAX_REPLY_BYTES + len(line)
    assert reply_socket.closed
    assert (smtp.sock, smtp.file) == (None, None)


def test_a_reply_of_many_short_lines_meets_the_same_cap():
    reply_socket = _ReplySocket(b"250-a\r\n")

    with pytest.raises(email_module._ReplyTooLongError):
        _smtp_reading(reply_socket).getreply()

    assert reply_socket.bytes_read <= email_module._MAX_REPLY_BYTES + 7


def test_one_line_too_long_for_smtplib_says_the_same():
    reply_socket = _ReplySocket(b"250 " + b"x" * 20000 + b"\r\n")

    with pytest.raises(email_module._ReplyTooLongError):
        _smtp_reading(reply_socket).getreply()

    assert reply_socket.closed


def test_a_long_reply_under_the_cap_is_read_as_it_always_was():
    """60 KiB of capabilities, far more than a real EHLO answer, and the cap counts each reply on its own."""
    middle = [b"250-" + b"x" * 996 + b"\r\n"] * 60
    lines = iter([*middle, b"250 last\r\n", *middle, b"250 last again\r\n"])
    reply_socket = _ReplySocket(b"")
    reply_socket.readline = lambda size=-1: next(lines)  # type: ignore[method-assign]
    smtp = _smtp_reading(reply_socket)

    for last in (b"last", b"last again"):
        code, message = smtp.getreply()
        assert code == 250
        assert message.endswith(last)
    assert not reply_socket.closed


def test_a_slow_server_that_finishes_inside_the_limit_isnt_cut(mail, monkeypatch):
    """Many lines, none of them the last for a while: a working server's reply is left alone."""
    monkeypatch.setattr(email_module, "_TRY_DEADLINE_SECONDS", 5.0)
    server = mail()
    session = server._session

    def slow_banner(conn: socket.socket) -> None:
        for _ in range(10):
            conn.sendall(b"220-still here\r\n")
            time.sleep(0.02)
        session(conn)

    server._session = slow_banner
    outcome, _ = _one_try({"smtp_host": "127.0.0.1", "smtp_port": server.port, "use_tls": False, "to": "a@example.com"})

    assert outcome is not None
    assert outcome.delivered is True
    assert server.delivered == [["a@example.com"]]


@pytest.mark.parametrize(("addresses", "seconds"), [(1, 175), (2, 185), (25, 415), (73, 895), (74, 900), (84, 900), (1000, 900)])
def test_a_tries_limit_grows_with_its_addresses_up_to_a_cap(addresses, seconds):
    """Each further address is one more step a working server can take up to the socket timeout over."""
    assert email_module._try_limit_seconds(addresses) == seconds


_TIME_SCALE = 300  # the real times over this: it runs fast, and the arithmetic is the one a real server meets


@pytest.fixture
def short_times(monkeypatch):
    monkeypatch.setattr(email_module, "_TRY_DEADLINE_SECONDS", 175 / _TIME_SCALE)
    monkeypatch.setattr(email_module, "_SECONDS_PER_ADDRESS", 10 / _TIME_SCALE)
    monkeypatch.setattr(email_module, "_TRY_DEADLINE_CAP_SECONDS", 900 / _TIME_SCALE)


def _slow_on_each_recipient(server: _Smtp, seconds: float) -> None:
    """The same server, taking ``seconds`` over each RCPT and answering everything else at once: a recipient check, or a tarpit."""
    session = server._session

    def slow(conn: socket.socket) -> None:
        session(_SlowRcpt(conn, seconds))

    server._session = slow


class _SlowRcpt:
    """A connection that waits before it answers a RCPT."""

    def __init__(self, conn: socket.socket, seconds: float) -> None:
        self._conn, self._seconds, self._last = conn, seconds, b""

    def makefile(self, mode: str):
        reader = self._conn.makefile(mode)
        outer = self

        class Reader:
            def readline(self) -> bytes:
                outer._last = reader.readline()
                return outer._last

        return Reader()

    def sendall(self, data: bytes) -> None:
        if self._last.upper().startswith(b"RCPT"):
            time.sleep(self._seconds)
        self._conn.sendall(data)

    def close(self) -> None:
        self._conn.close()


def _send_to_the_channels_addresses(addresses: list[str], server: _Smtp) -> tuple[DeliveryOutcome, float]:
    channel = NotificationChannel(id=str(uuid.uuid4()), channel_type="email", config={**_config(server), "to": addresses})
    started = time.monotonic()
    outcome = email_module.EmailDispatcher()._send_sync(channel, "ops-team", "s", "b")
    return outcome, time.monotonic() - started


def test_a_working_server_isnt_cut_on_a_channel_with_many_addresses(mail, short_times):
    """25 addresses at 7.5 s per RCPT: 187.5 s, inside every socket timeout, and past a limit that counts one address."""
    addresses = [f"u{number}@example.com" for number in range(25)]
    server = mail()
    _slow_on_each_recipient(server, 7.5 / _TIME_SCALE)

    outcome, took = _send_to_the_channels_addresses(addresses, server)

    assert took > 175 / _TIME_SCALE, "the server has to take longer than one address's limit, or this shows nothing"
    assert (outcome.delivered, outcome.problem) == (True, None)
    assert outcome.sent_to == tuple(addresses)
    assert server.delivered == [addresses]


def test_a_channel_with_many_addresses_still_stops_at_the_cap(mail, short_times):
    """Past 74 addresses the limit stops growing, so a server that takes its time over each can run out of it."""
    addresses = [f"u{number}@example.com" for number in range(email_module.MAX_CHANNEL_ADDRESSES)]
    server = mail()
    _slow_on_each_recipient(server, 9.5 / _TIME_SCALE)

    outcome, took = _send_to_the_channels_addresses(addresses, server)

    # Without the cap the limit would be 1165 s on the same scale, this server needs 950 s, and it would be delivered.
    assert (outcome.delivered, outcome.problem) == (False, "timeout")
    assert took >= 900 / _TIME_SCALE
    assert server.delivered == []


# --- how much of a list a try holds -----------------------------------------------------------


class _RefusesEveryone(_Smtp):
    """Refuses every recipient with a reply of exactly the cap, the longest smtplib is let keep."""

    def __init__(self) -> None:
        super().__init__()
        self.recipients_seen = 0
        filler = email_module._MAX_REPLY_BYTES - 4 - 2  # the last line's "550 " and its line end
        lines = []
        while filler > 8000:
            lines.append(b"550-" + b"x" * 7992 + b"\r\n")
            filler -= 7992 + 6
        self.refusal = b"".join(lines) + b"550 " + b"y" * filler + b"\r\n"
        assert len(self.refusal) == email_module._MAX_REPLY_BYTES

    def _session(self, conn: socket.socket) -> None:
        try:
            reader = conn.makefile("rb")
            conn.sendall(b"220 fake\r\n")
            while raw := reader.readline():
                verb = raw.split(b" ")[0].strip().upper()
                if verb == b"RCPT":
                    self.recipients_seen += 1
                    conn.sendall(self.refusal)
                elif verb == b"QUIT":
                    conn.sendall(b"221 bye\r\n")
                    return
                else:
                    conn.sendall(b"250 fake\r\n")
        except OSError:
            pass
        finally:
            conn.close()


def test_a_server_refusing_a_whole_list_at_length_leaves_the_try_holding_little(mail):
    """Each reply is within the cap, and smtplib keeps every refusal's text until the send ends. 100 of them were 6.4 MB."""
    server = _RefusesEveryone()
    channel = NotificationChannel(id="c", channel_type="email", config={
        **_config(server), "to": [f"person{position}@example.com" for position in range(email_module.MAX_CHANNEL_ADDRESSES)],
    })
    try:
        tracemalloc.start()
        outcome = email_module.EmailDispatcher()._send_sync(channel, "ops-team", "s", "b")
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
        server.stop()

    assert server.recipients_seen == email_module.MAX_CHANNEL_ADDRESSES
    assert (outcome.delivered, outcome.problem) == (False, "error")
    assert peak < 2 * 1024 * 1024


def test_what_a_refusal_keeps_of_a_reply_is_its_code_and_a_short_excerpt(mail):
    server = _RefusesEveryone()
    kept: dict = {}
    limit = email_module._TryLimit()
    limit.count_from(time.monotonic(), 5.0)
    try:
        with email_module.PinnedSMTP("127.0.0.1", server.port, ["127.0.0.1"], 5.0, limit) as smtp:
            smtp.ehlo()
            smtp.mail("a@example.com")
            kept["reply"] = smtp.rcpt("b@example.com")
    finally:
        server.stop()

    code, reply = kept["reply"]
    assert code == 550
    assert 0 < len(reply) <= 200


@pytest.mark.parametrize("written", [",".join, list], ids=["one string", "a list"])
async def test_an_older_row_over_the_limit_is_refused_with_its_own_sentence_and_sends_nothing(client, mail, monkeypatch, written):
    server = mail()
    tries = 0
    deliver = email_module.EmailDispatcher.deliver

    async def counted(*args, **kwargs):
        nonlocal tries
        tries += 1
        return await deliver(*args, **kwargs)

    monkeypatch.setattr(email_module.EmailDispatcher, "deliver", counted)
    addresses = [f"person{position}@example.com" for position in range(email_module.MAX_CHANNEL_ADDRESSES + 1)]
    channel_id = await _row(_config(server, to=written(addresses)))

    record = await notification_service.send("email", "ops-team", "S", "B")
    answer = await client.post(f"{CORE}/{channel_id}/test")

    assert tries == 2  # one for the send, one for the Test: another try would read the same row
    assert server.delivered == []
    assert (record.status, record.error) == ("failed", notifications_module.TOO_MANY_ADDRESSES_MESSAGE)
    assert (answer.json()["data"]["delivered"], answer.json()["data"]["message"]) == (False, notifications_module.TOO_MANY_ADDRESSES_MESSAGE)
    assert "100" in notifications_module.TOO_MANY_ADDRESSES_MESSAGE


async def test_an_older_row_at_the_limit_still_sends(mail):
    server = mail()
    await _row(_config(server, to=[f"person{position}@example.com" for position in range(email_module.MAX_CHANNEL_ADDRESSES)]))

    record = await notification_service.send("email", "ops-team", "S", "B")

    assert record.status == "sent"
    assert len(server.delivered[0]) == email_module.MAX_CHANNEL_ADDRESSES


def test_a_finished_try_leaves_no_timer_running(mail):
    server = mail()
    before = {thread for thread in threading.enumerate() if isinstance(thread, threading.Timer)}

    outcome, _ = _one_try({"smtp_host": "127.0.0.1", "smtp_port": server.port, "use_tls": False, "to": "a@example.com"})

    assert outcome is not None
    assert outcome.delivered is True
    assert {thread for thread in threading.enumerate() if isinstance(thread, threading.Timer)} == before


def test_a_failure_before_the_limit_keeps_its_own_answer(mail):
    """A connection that drops isn't a timeout just because a limit exists."""
    server = mail()

    def drop(conn: socket.socket) -> None:
        conn.close()

    server._session = drop
    outcome, _ = _one_try({"smtp_host": "127.0.0.1", "smtp_port": server.port, "use_tls": False, "to": "a@example.com"})

    assert outcome is not None
    assert (outcome.delivered, outcome.problem) == (False, "error")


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
    # No thread has ever been in accept() on this port: on Linux, closing a socket under one leaves it listening for one more connection.
    with socket.create_server(("127.0.0.1", 0)) as unused:
        port = unused.getsockname()[1]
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
