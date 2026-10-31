"""What a webhook or Slack server sends back costs a bounded time and a bounded number of bytes.

Each of these URLs is a tenant's to name, and all a delivery needs of the answer is its status.

    a body of any size, compressed or not ──▶ 64 KiB at most is read and thrown away: the status is the answer
    a body sent a byte at a time ───────────▶ the same, for 2 s at most
    a receiver still writing a short answer ▶ isn't cut for it
    headers too long to be headers ─────────▶ refused by the HTTP layer, at its 100 KiB
    headers or a status sent a byte at a time ▶ the overall limit ends it, and it is a timeout
    "still working" answers without end ────▶ the same

The server here is a real socket on loopback. Its ``bytes_sent`` counts what it managed to hand to the
kernel, so it is what the client read and what the kernel's buffers could hold on top of that.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import socket
import ssl
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.models.notification import NotificationChannel
from agenttel_server.platform import destinations
from agenttel_server.platform.dispatchers.base import DeliveryOutcome
from agenttel_server.platform.dispatchers.slack import SlackDispatcher
from agenttel_server.platform.dispatchers.webhook import WebhookDispatcher
from tests.test_channel_destinations import _certificate

_MOST_BYTES = 128 * 1024 * 1024  # so a client with no cap holds this much and no more
_NEVER_READ_MORE_THAN = 32 * 1024 * 1024  # what the client should read, and what the kernel can hold on loopback at most
_CHUNK = b"x" * 65536
_ANSWERED_AT_ONCE = 5.0  # under the client's own 10 s for a read, and loose: a whole test run can pause for seconds
_SHORT_LIMIT = 0.3

Answer = Callable[["_Server", socket.socket], None]


class _Server:
    """Reads a request, then answers it with ``answer``, on each connection."""

    def __init__(self, answer: Answer, tls: ssl.SSLContext | None = None) -> None:
        self._answer, self._tls = answer, tls
        self._sock = socket.create_server(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self.bytes_sent = 0
        self.got_request = threading.Event()
        self._conns: list[socket.socket] = []
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        while True:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            self._conns.append(conn)
            threading.Thread(target=self._session, args=(conn,), daemon=True).start()

    def _session(self, conn: socket.socket) -> None:
        try:
            if self._tls is not None:
                conn = self._tls.wrap_socket(conn, server_side=True)
            _read_request(conn)
            self.got_request.set()
            self._answer(self, conn)
        except OSError:
            pass
        finally:
            conn.close()

    def send(self, conn: socket.socket, data: bytes) -> None:
        conn.sendall(data)
        self.bytes_sent += len(data)

    def stop(self) -> None:
        self._sock.close()
        for conn in self._conns:
            with contextlib.suppress(OSError):
                conn.shutdown(socket.SHUT_RDWR)


def _read_request(conn: socket.socket) -> None:
    data = b""
    while b"\r\n\r\n" not in data:
        data += conn.recv(4096)
    head, _, body = data.partition(b"\r\n\r\n")
    length = re.search(rb"content-length: (\d+)", head, re.IGNORECASE)
    left = int(length[1]) - len(body) if length else 0
    while left > 0:
        left -= len(conn.recv(4096))


def _flood(server: _Server, conn: socket.socket, unit: bytes = _CHUNK) -> None:
    """``unit`` as fast as it can, up to ``_MOST_BYTES``, then the connection held open."""
    while server.bytes_sent < _MOST_BYTES:
        server.send(conn, unit)
    conn.recv(1)


def _drip(server: _Server, conn: socket.socket, unit: bytes, every: float = 0.02) -> None:
    while True:
        server.send(conn, unit)
        time.sleep(every)


def _body_flood(status: bytes, *headers: bytes) -> Answer:
    def answer(server: _Server, conn: socket.socket) -> None:
        server.send(conn, b"HTTP/1.1 " + status + b"\r\n" + b"".join(one + b"\r\n" for one in headers) + b"\r\n")
        _flood(server, conn)

    return answer


def _body_drip(server: _Server, conn: socket.socket) -> None:
    server.send(conn, b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n")
    _drip(server, conn, b"x")


def _header_drip(server: _Server, conn: socket.socket) -> None:
    server.send(conn, b"HTTP/1.1 200 OK\r\n")
    _drip(server, conn, b"X-Still: here\r\n")


def _status_line_drip(server: _Server, conn: socket.socket) -> None:
    _drip(server, conn, b"H", every=0.05)


def _header_flood(server: _Server, conn: socket.socket) -> None:
    server.send(conn, b"HTTP/1.1 200 OK\r\n")
    _flood(server, conn, b"X-Long: " + b"x" * 8000 + b"\r\n")


def _one_endless_header(server: _Server, conn: socket.socket) -> None:
    server.send(conn, b"HTTP/1.1 200 OK\r\nX-Long: ")
    _flood(server, conn)


def _informational_flood(server: _Server, conn: socket.socket) -> None:
    _flood(server, conn, b"HTTP/1.1 102 Processing\r\n\r\n" * 100)


@pytest.fixture
def serve(monkeypatch):
    monkeypatch.setattr(settings, "notify_allowed_private_destinations", "127.0.0.1")
    destinations._parse_allowlist.cache_clear()
    servers: list[_Server] = []

    def start(answer: Answer, tls: ssl.SSLContext | None = None) -> _Server:
        servers.append(_Server(answer, tls))
        return servers[-1]

    yield start
    for server in servers:
        server.stop()
    destinations._parse_allowlist.cache_clear()


def _channel(kind: str, server: _Server) -> NotificationChannel:
    key = "url" if kind == "webhook" else "webhook_url"
    return NotificationChannel(id=str(uuid.uuid4()), channel_type=kind, config={key: f"http://127.0.0.1:{server.port}/hook"})


_KINDS = ["webhook", "slack"]


async def _deliver(kind: str, server: _Server) -> tuple[DeliveryOutcome, float]:
    """One try, stopped by this test if it runs on, so a try with no limit fails here and holds up nothing else."""
    dispatcher = WebhookDispatcher() if kind == "webhook" else SlackDispatcher()
    started = time.monotonic()
    outcome = await asyncio.wait_for(dispatcher.deliver(_channel(kind, server), "r", "S", "B"), 2 * _ANSWERED_AT_ONCE)
    return outcome, time.monotonic() - started


@pytest.mark.parametrize("kind", _KINDS)
@pytest.mark.parametrize("answer", [
    _body_flood(b"200 OK", b"Content-Length: 999999999999"),
    _body_flood(b"200 OK"),  # until the connection closes
    _body_flood(b"200 OK", b"Transfer-Encoding: chunked"),
    _body_flood(b"200 OK", b"Content-Encoding: gzip", b"Content-Length: 999999999999"),
], ids=["with_a_length", "until_it_closes", "chunked", "gzip"])
async def test_a_body_of_any_size_isnt_read(serve, kind, answer):
    server = serve(answer)

    outcome, took = await _deliver(kind, server)

    assert (outcome.delivered, outcome.status_code, outcome.problem) == (True, 200, None)
    assert took < _ANSWERED_AT_ONCE
    assert server.bytes_sent < _NEVER_READ_MORE_THAN


@pytest.mark.parametrize("kind", _KINDS)
async def test_a_refusal_with_a_body_of_any_size_is_still_that_refusal(serve, kind):
    server = serve(_body_flood(b"503 Service Unavailable", b"Content-Length: 999999999999"))

    outcome, took = await _deliver(kind, server)

    assert (outcome.delivered, outcome.status_code, outcome.problem) == (False, 503, "http")
    assert took < _ANSWERED_AT_ONCE
    assert server.bytes_sent < _NEVER_READ_MORE_THAN


class _AcknowledgesFirst:
    """Answers 200 at once, keeps writing while it works, and notes whether it got to the end. A handler that stops on a disconnect stops here."""

    def __init__(self, steps: int, every: float) -> None:
        self.steps, self.every = steps, every
        self.ended = threading.Event()
        self.how = ""

    def __call__(self, server: _Server, conn: socket.socket) -> None:
        try:
            conn.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n")
            for _ in range(self.steps):
                time.sleep(self.every)
                conn.sendall(b"9\r\nworking..\r\n")
            conn.sendall(b"0\r\n\r\n")
            self.how = "finished"
        except OSError:
            self.how = "cut"
        finally:
            self.ended.set()


@pytest.mark.parametrize("kind", _KINDS)
async def test_a_receiver_that_answers_first_isnt_cut_for_a_short_answer(serve, kind):
    receiver = _AcknowledgesFirst(steps=5, every=0.1)

    outcome, _ = await _deliver(kind, serve(receiver))

    assert await asyncio.to_thread(receiver.ended.wait, 5)
    assert (outcome.delivered, outcome.status_code) == (True, 200)
    assert receiver.how == "finished"


@pytest.mark.parametrize("kind", _KINDS)
async def test_an_answer_that_goes_on_is_closed_after_its_time_with_its_status_kept(serve, monkeypatch, kind):
    monkeypatch.setattr(destinations, "_DISCARD_SECONDS", 0.3)
    receiver = _AcknowledgesFirst(steps=200, every=0.05)

    outcome, took = await _deliver(kind, serve(receiver))

    assert (outcome.delivered, outcome.status_code) == (True, 200)
    assert 0.3 <= took < _ANSWERED_AT_ONCE
    assert await asyncio.to_thread(receiver.ended.wait, 5)
    assert receiver.how == "cut"


async def test_an_answer_stops_being_read_at_its_bytes(serve):
    """All a body costs is what fits under the limit: nothing past it is asked for."""
    asked_for = 0

    class _Endless(httpx.AsyncByteStream):
        async def __aiter__(self):
            nonlocal asked_for
            while True:
                asked_for += 1
                yield b"x" * 16384

    transport = destinations._StatusOnlyTransport(httpx.MockTransport(lambda request: httpx.Response(200, stream=_Endless())))
    answer = await transport.handle_async_request(httpx.Request("POST", "http://127.0.0.1:9/hook"))

    assert answer.status_code == 200
    assert asked_for == 4  # 64 KiB
    assert (destinations._DISCARD_BYTES, destinations._DISCARD_SECONDS) == (64 * 1024, 2.0)
    await transport.aclose()


@pytest.mark.parametrize("failure", [httpx.ReadError("gone"), httpx.RemoteProtocolError("cut short")], ids=["read", "protocol"])
async def test_a_body_that_breaks_off_doesnt_change_the_status(serve, failure):
    class _Breaks(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"some"
            raise failure

    transport = destinations._StatusOnlyTransport(httpx.MockTransport(lambda request: httpx.Response(500, stream=_Breaks())))

    answer = await transport.handle_async_request(httpx.Request("POST", "http://127.0.0.1:9/hook"))

    assert answer.status_code == 500
    await transport.aclose()


@pytest.mark.parametrize("kind", _KINDS)
async def test_a_body_sent_a_byte_at_a_time_isnt_waited_for(serve, kind):
    outcome, took = await _deliver(kind, serve(_body_drip))

    assert (outcome.delivered, outcome.status_code) == (True, 200)
    assert took < _ANSWERED_AT_ONCE


@pytest.mark.parametrize("kind", _KINDS)
@pytest.mark.parametrize("answer", [_header_flood, _one_endless_header], ids=["many_lines", "one_line"])
async def test_headers_too_long_to_be_headers_end_it_at_once(serve, kind, answer):
    server = serve(answer)

    outcome, took = await _deliver(kind, server)

    assert (outcome.delivered, outcome.problem) == (False, "unreachable")
    assert took < _ANSWERED_AT_ONCE
    assert server.bytes_sent < _NEVER_READ_MORE_THAN


@pytest.mark.parametrize("kind", _KINDS)
@pytest.mark.parametrize("answer", [_header_drip, _status_line_drip, _informational_flood], ids=["headers", "status_line", "informational"])
async def test_an_answer_that_never_finishes_ends_at_the_limit(serve, monkeypatch, kind, answer):
    """Each of these keeps a per-read timeout from ever passing: only the overall limit can end it."""
    monkeypatch.setattr(destinations, "_ANSWER_LIMIT_SECONDS", _SHORT_LIMIT)
    server = serve(answer)

    outcome, took = await _deliver(kind, server)

    assert (outcome.delivered, outcome.problem) == (False, "timeout")
    assert _SHORT_LIMIT <= took < _SHORT_LIMIT + _ANSWERED_AT_ONCE
    assert server.got_request.is_set()


@pytest.mark.parametrize("kind", _KINDS)
async def test_a_channels_test_ends_in_the_limit_too(client, serve, monkeypatch, kind):
    monkeypatch.setattr(destinations, "_ANSWER_LIMIT_SECONDS", _SHORT_LIMIT)
    channel = _channel(kind, serve(_header_drip))
    await storage.save_channel(channel)

    data = (await client.post(f"/api/notifications/channels/{channel.id}/test")).json()["data"]

    assert data["delivered"] is False
    assert data["message"].endswith("didn't answer in time")


@pytest.mark.parametrize("kind", _KINDS)
async def test_a_channels_test_gets_the_status_of_an_answer_too_big_to_read(client, serve, kind):
    server = serve(_body_flood(b"200 OK", b"Content-Length: 999999999999"))
    channel = _channel(kind, server)
    await storage.save_channel(channel)

    started = time.monotonic()
    data = (await client.post(f"/api/notifications/channels/{channel.id}/test")).json()["data"]

    assert data["delivered"] is True
    assert time.monotonic() - started < _ANSWERED_AT_ONCE
    assert server.bytes_sent < _NEVER_READ_MORE_THAN


@pytest.mark.parametrize(("answer", "ends_with"), [
    (_body_flood(b"200 OK", b"Content-Length: 999999999999"), 200),
    (_header_drip, None),
], ids=["a_body_of_any_size", "headers_that_never_end"])
async def test_it_holds_inside_tls_too(serve, tmp_path, monkeypatch, answer, ends_with):
    """Shutting a TLS connection mid-answer doesn't wait on the server. The client is the one a channel has, with its trust swapped."""
    monkeypatch.setattr(settings, "notify_allowed_private_destinations", "localhost")
    destinations._parse_allowlist.cache_clear()
    monkeypatch.setattr(destinations, "_ANSWER_LIMIT_SECONDS", _SHORT_LIMIT)
    cert, key = _certificate(tmp_path, "localhost")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server = serve(answer, context)
    transport = destinations._StatusOnlyTransport(httpx.AsyncHTTPTransport(verify=ssl.create_default_context(cafile=str(cert))))

    started = time.monotonic()
    async with httpx.AsyncClient(timeout=10.0, transport=transport) as client:
        request = client.post(f"https://localhost:{server.port}/hook", json={})
        if ends_with is None:
            with pytest.raises(httpx.TimeoutException):
                await destinations.within_answer_limit(request)
        else:
            assert (await destinations.within_answer_limit(request)).status_code == ends_with

    assert time.monotonic() - started < _ANSWERED_AT_ONCE
    assert server.got_request.is_set()
    assert server.bytes_sent < _NEVER_READ_MORE_THAN


def test_a_working_server_isnt_cut_and_a_test_gets_its_answer_through_nginx():
    """Each step just inside its own timeout, and the limit above them all. /api/ keeps nginx's 60 s, so a Test's answer gets back."""
    connect, write_headers, write_body, answer = 10.0, 10.0, 10.0, 10.0
    slowest_working = destinations._LOOKUP_TIMEOUT_SECONDS + connect + write_headers + write_body + answer
    assert slowest_working <= destinations._ANSWER_LIMIT_SECONDS

    conf = (Path(__file__).parents[2] / "frontend" / "nginx.conf").read_text()
    api = re.search(r"location /api/ \{(.*?)\n    \}", conf, re.DOTALL)
    assert api
    assert "proxy_read_timeout" not in api[1]
    the_lookup_before_it = destinations._LOOKUP_TIMEOUT_SECONDS
    assert the_lookup_before_it + destinations._ANSWER_LIMIT_SECONDS < 60


async def test_an_answer_stops_being_read_at_its_chunks(serve):
    """Parsing a chunk costs the event loop and a clock can't cut it, so one-byte chunks can't run to the byte limit."""
    asked_for = 0

    class _OneByteAtATime(httpx.AsyncByteStream):
        async def __aiter__(self):
            nonlocal asked_for
            while True:
                asked_for += 1
                yield b"x"

    transport = destinations._StatusOnlyTransport(httpx.MockTransport(lambda request: httpx.Response(200, stream=_OneByteAtATime())))
    answer = await transport.handle_async_request(httpx.Request("POST", "http://127.0.0.1:9/hook"))

    assert answer.status_code == 200
    assert asked_for == destinations._DISCARD_CHUNKS == 64
    await transport.aclose()


async def test_a_bad_tls_record_after_the_status_doesnt_change_it(serve):
    class _Breaks(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"some"
            raise ssl.SSLError("record layer failure")

    transport = destinations._StatusOnlyTransport(httpx.MockTransport(lambda request: httpx.Response(200, stream=_Breaks())))

    answer = await transport.handle_async_request(httpx.Request("POST", "http://127.0.0.1:9/hook"))

    assert answer.status_code == 200
    await transport.aclose()
