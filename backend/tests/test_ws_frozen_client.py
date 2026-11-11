"""A client that stops reading, on real sockets through real uvicorn.

    its buffer fills ──▶ a send to it waits ──▶ at most the bound, and then it's forgotten and closed
    closing it ───────▶ it gets the close wait to answer, and then the connection is cut

Everything here stays on loopback.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import socket
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any, NamedTuple

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, WebSocket
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from agenttel_server.auth import ws_tickets
from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import Role, UserCreate
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.main import app as main_app
from agenttel_server.ws import endpoint
from agenttel_server.ws import events as ws_events
from agenttel_server.ws.endpoint import router as ws_router
from agenttel_server.ws.events import EventBus, event_bus
from agenttel_server.ws.transport import WebSocketTransportMiddleware, transport_of

BLOB = "x" * (8 * 1024 * 1024)  # far past any buffer between here and the client
BOUND = 0.3
# Time for a bound to pass and a loaded machine to get round to it, short of what the old close took.
MARGIN = 5.0


class _Served(uvicorn.Server):
    """Says when it is listening, and has no signals of its own to set up in a test's event loop."""

    def __init__(self, config: uvicorn.Config) -> None:
        super().__init__(config)
        self.listening = asyncio.Event()

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets)
        self.listening.set()

    def install_signal_handlers(self) -> None:
        pass


class Site(NamedTuple):
    port: int
    http: httpx.AsyncClient
    server: _Served


_arrived = asyncio.Event()


@pytest.fixture
async def auth_on(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    await auth_storage.initialize(storage.db)
    monkeypatch.setattr(ws_events, "SEND_WAIT_SECONDS", BOUND, raising=False)
    monkeypatch.setattr(ws_events, "CLOSE_WAIT_SECONDS", BOUND)
    plain_connect, plain_disconnect = event_bus.connect, event_bus.disconnect

    def connect_and_say(*args: Any, **kwargs: Any) -> None:
        plain_connect(*args, **kwargs)
        _arrived.set()

    def disconnect_and_say(ws: WebSocket) -> None:
        plain_disconnect(ws)
        _arrived.set()

    monkeypatch.setattr(event_bus, "connect", connect_and_say)
    monkeypatch.setattr(event_bus, "disconnect", disconnect_and_say)


async def _serve(app: Any, ws: str, **config: Any) -> AsyncIterator[Site]:
    server = _Served(uvicorn.Config(
        app, host="127.0.0.1", port=0, loop="asyncio", ws=ws, lifespan="off", log_level="warning",
        timeout_graceful_shutdown=1, **config,
    ))
    task = asyncio.create_task(server.serve())
    await asyncio.wait_for(server.listening.wait(), MARGIN)
    port = server.servers[0].sockets[0].getsockname()[1]
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=30) as http:
        yield Site(port, http, server)
    server.should_exit = True
    await task


def _publishing_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(WebSocketTransportMiddleware)
    app.include_router(ws_router)

    @app.post("/publish/{tenant}")
    async def publish(tenant: str) -> dict:
        await event_bus.publish("big", {"blob": BLOB}, tenant_id=tenant)
        return {"clients": event_bus.client_count}

    return app


@pytest.fixture(params=["auto", "websockets-sansio", "websockets"])
async def site(request, auth_on) -> AsyncIterator[Site]:
    async for served in _serve(_publishing_app(), request.param):
        yield served


async def _user(tenant: str, role: Role = Role.VIEWER) -> tuple[str, str]:
    name = f"u{uuid.uuid4().hex[:10]}"
    user = await auth_storage.create_user(UserCreate(
        username=name, password="a-test-password-1", email=f"{name}@test.local", role=role, tenant_id=tenant,
    ))
    return user.id, JWTManager(settings.jwt_secret_key).create_access_token(user.id, name, role.value, tenant)


def _tenant() -> str:
    return f"t-{uuid.uuid4().hex[:8]}"


async def _ticket_for(token: str) -> str:
    """The socket's one-time ticket for this login, as POST /api/auth/ws-ticket issues it."""
    login = JWTManager(settings.jwt_secret_key).verify_token(token)
    return await ws_tickets.issue_ticket(login["sub"], login["tid"], float(login["exp"]))


async def _silent_client(port: int, token: str, path: str = "/ws/events") -> socket.socket:
    """A socket through the handshake that reads nothing more until a test says so, with little room to read into."""
    ticket = await _ticket_for(token)
    sock = socket.socket()
    sock.setblocking(False)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2048)
    loop = asyncio.get_running_loop()
    await loop.sock_connect(sock, ("127.0.0.1", port))
    key = base64.b64encode(os.urandom(16)).decode()
    await loop.sock_sendall(sock, (
        f"GET {path}?ticket={ticket} HTTP/1.1\r\nHost: test\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
    ).encode())
    answer = b""
    while b"\r\n\r\n" not in answer:
        answer += await loop.sock_recv(sock, 1)
    assert b" 101 " in answer
    return sock


async def _read_until_it_ends(sock: socket.socket) -> bytes:
    """Reads and answers nothing, as a client that never answers a close. Returns once the connection has ended."""
    loop = asyncio.get_running_loop()
    seen = bytearray()
    try:
        while chunk := await loop.sock_recv(sock, 1024 * 1024):
            seen += chunk
    except ConnectionError:
        pass
    return bytes(seen)


async def _bus_holds(tenant: str, count: int) -> None:
    """A socket's handler registers it just after the 101 and forgets it as it ends, so a test waits for that."""
    while sum(1 for held in event_bus._clients.values() if held == tenant) != count:
        _arrived.clear()
        await _arrived.wait()


async def _a_send_waiting(tenant: str) -> asyncio.Task[None]:
    """Publishes something too big for what's in between until a send is left waiting on the client."""
    while True:
        publish = asyncio.create_task(event_bus.publish("big", {"blob": BLOB}, tenant_id=tenant))
        done, _ = await asyncio.wait([publish], timeout=0.1)
        if not done:
            return publish


# --- what a publish costs ---------------------------------------------------------------------


async def test_a_request_that_publishes_answers_within_the_bound_and_then_never_waits_again(site):
    tenant = _tenant()
    _, token = await _user(tenant)
    silent = await _silent_client(site.port, token)
    await asyncio.wait_for(_bus_holds(tenant, 1), MARGIN)

    took = []
    for _ in range(3):
        started = time.monotonic()
        answer = await asyncio.wait_for(site.http.post(f"/publish/{tenant}"), BOUND + MARGIN)
        took.append(time.monotonic() - started)
        assert answer.status_code == 200

    assert max(took) < BOUND + MARGIN
    assert sum(1 for held in event_bus._clients.values() if held == tenant) == 0
    await asyncio.wait_for(_read_until_it_ends(silent), BOUND + MARGIN)  # so it can reconnect, rather than wait for events that won't come
    silent.close()


async def test_a_client_that_catches_up_within_the_bound_isnt_dropped(site, monkeypatch):
    monkeypatch.setattr(ws_events, "SEND_WAIT_SECONDS", 20.0, raising=False)
    tenant = _tenant()
    _, token = await _user(tenant)
    slow = await _silent_client(site.port, token)
    await asyncio.wait_for(_bus_holds(tenant, 1), MARGIN)
    publish = await _a_send_waiting(tenant)

    reading = asyncio.create_task(_read_until_it_ends(slow))
    await asyncio.wait_for(publish, MARGIN)

    assert sum(1 for held in event_bus._clients.values() if held == tenant) == 1
    reading.cancel()
    slow.close()


async def test_a_stalled_client_doesnt_hold_up_the_others_or_cost_a_bound_each(monkeypatch):
    class Stalled:
        scope: dict = {}

        async def send_text(self, data: str) -> None:
            await asyncio.Event().wait()

        async def close(self, code: int = 1000, reason: str = "") -> None:
            await asyncio.Event().wait()

    class Reads:
        scope: dict = {}

        def __init__(self) -> None:
            self.got: list[str] = []

        async def send_text(self, data: str) -> None:
            self.got.append(data)

    bound = 1.0
    monkeypatch.setattr(ws_events, "SEND_WAIT_SECONDS", bound, raising=False)
    monkeypatch.setattr(ws_events, "CLOSE_WAIT_SECONDS", 0.01)
    bus = EventBus()
    reads = Reads()
    for ws in (Stalled(), Stalled(), Stalled(), reads):
        bus.connect(ws, tenant_id="t")  # type: ignore[arg-type]

    started = time.monotonic()
    publish = asyncio.create_task(bus.publish("e", {}, tenant_id="t"))
    await asyncio.wait([publish], timeout=bound / 10)

    assert len(reads.got) == 1
    assert not publish.done()
    await publish
    assert time.monotonic() - started < bound * 2.5  # one after another would be three
    assert bus.client_count == 1

    started = time.monotonic()
    await bus.publish("e", {}, tenant_id="t")
    assert time.monotonic() - started < bound / 2
    assert len(reads.got) == 2
    await asyncio.gather(*bus._closing)


async def test_the_app_keeps_a_sockets_transport_for_this():
    assert main_app.user_middleware[0].cls is WebSocketTransportMiddleware


# --- what ends the connection -----------------------------------------------------------------


async def test_a_deactivated_client_that_never_reads_loses_its_connection(site, monkeypatch):
    monkeypatch.setattr(ws_events, "SEND_WAIT_SECONDS", 60.0, raising=False)
    tenant = _tenant()
    user_id, token = await _user(tenant)
    frozen = await _silent_client(site.port, token)
    await asyncio.wait_for(_bus_holds(tenant, 1), MARGIN)
    publish = await _a_send_waiting(tenant)

    assert event_bus.close_user(user_id) is not None

    # With a minute left on its bound, the send only ends when the connection does, and nothing has read.
    await asyncio.wait_for(publish, BOUND + MARGIN)
    await asyncio.wait_for(_read_until_it_ends(frozen), MARGIN)
    frozen.close()


async def test_a_client_that_reads_but_never_answers_the_close_loses_its_connection_on_time(site):
    tenant = _tenant()
    user_id, token = await _user(tenant)
    client = await _silent_client(site.port, token)
    await asyncio.wait_for(_bus_holds(tenant, 1), MARGIN)

    started = time.monotonic()
    event_bus.close_user(user_id)
    seen = await asyncio.wait_for(_read_until_it_ends(client), BOUND + MARGIN)

    assert time.monotonic() - started >= BOUND * 0.8  # it did get its time to answer
    assert (4001).to_bytes(2, "big") in seen
    client.close()


async def test_a_client_that_answers_the_close_gets_4001(site):
    tenant = _tenant()
    user_id, token = await _user(tenant)
    async with connect(f"ws://127.0.0.1:{site.port}/ws/events?ticket={await _ticket_for(token)}") as client:
        await asyncio.wait_for(_bus_holds(tenant, 1), MARGIN)
        event_bus.close_user(user_id)
        with pytest.raises(ConnectionClosed) as closed:
            await asyncio.wait_for(client.recv(), MARGIN)
    assert closed.value.rcvd is not None and closed.value.rcvd.code == 4001


async def test_a_ping_that_cant_go_out_ends_the_connection(site, monkeypatch):
    """No publish is needed: the tick mustn't wait on the client for ever, or it stops checking the login too."""
    monkeypatch.setattr(endpoint, "PING_INTERVAL_SECONDS", 0.1)
    tenant = _tenant()
    _, token = await _user(tenant)
    frozen = await _silent_client(site.port, token)
    await asyncio.wait_for(_bus_holds(tenant, 1), MARGIN)
    publish = await _a_send_waiting(tenant)

    await asyncio.wait_for(_bus_holds(tenant, 0), 2 * BOUND + MARGIN)  # read only now: reading would let the ping out
    await asyncio.wait_for(publish, MARGIN)
    await asyncio.wait_for(_read_until_it_ends(frozen), MARGIN)
    frozen.close()


class _WatchedConnection:
    """Outermost, as the transport's middleware needs. Keeps the socket's send buffer small, and says when uvicorn lets the connection go."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self.transport: Any = None
        self.gone = asyncio.Event()

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "websocket":
            protocol = send.__self__
            self.transport = protocol.transport
            self.transport.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 8192)
            plain_lost = protocol.connection_lost

            def lost_and_say(exc: Exception | None) -> None:
                plain_lost(exc)
                self.gone.set()

            protocol.connection_lost = lost_and_say
        await self.app(scope, receive, send)


async def _kernel_filled(transport: Any, tenant: str) -> None:
    """Small events until the kernel takes no more and the transport holds some, under the 64 KiB a send waits at.
    On a machine so loaded the keepalive gets there first, the transport is closing and nothing more can be sent."""
    settled = 0
    while settled < 3 and not transport.is_closing():
        while transport.get_write_buffer_size() < 16 * 1024 and not transport.is_closing():
            await event_bus.publish("small", {"blob": "x" * 4096}, tenant_id=tenant)
        await asyncio.sleep(0.05)
        settled = settled + 1 if transport.get_write_buffer_size() >= 16 * 1024 else 0


@pytest.mark.parametrize("implementation", ["auto", "websockets-sansio", "websockets"])
async def test_a_client_frozen_when_uvicorns_keepalive_closes_it_loses_its_connection(auth_on, monkeypatch, implementation):
    """Nothing is being sent to it and the buffer is under the mark, so no send waits. uvicorn closes the socket, the
    tick's ping then fails for that, and the handler ends: without a cut, the close waits on a buffer that never drains."""
    tick = 3.0
    monkeypatch.setattr(endpoint, "PING_INTERVAL_SECONDS", tick)
    tenant = _tenant()
    _, token = await _user(tenant)
    watched = _WatchedConnection(_publishing_app())
    async for served in _serve(watched, implementation, ws_ping_interval=2.0, ws_ping_timeout=0.25):
        frozen = await _silent_client(served.port, token)
        await asyncio.wait_for(_bus_holds(tenant, 1), MARGIN)
        await asyncio.wait_for(_kernel_filled(watched.transport, tenant), MARGIN)

        await asyncio.wait_for(watched.gone.wait(), tick + BOUND + MARGIN)  # read nothing: reading would let the close out

        frozen.close()


@pytest.mark.parametrize("handler", [endpoint.ws_events, endpoint.ws_notifications], ids=["events", "notifications"])
async def test_a_handler_that_ends_any_other_way_cuts_its_connection_too(monkeypatch, handler):
    """The login check's store failing, say: anything the handler doesn't expect still ends it, with the client unread."""
    monkeypatch.setattr(ws_events, "CLOSE_WAIT_SECONDS", 0.01)
    aborted = asyncio.Event()

    class Transport:
        def abort(self) -> None:
            aborted.set()

    class Socket:
        scope = {"agenttel.transport": Transport()}
        query_params: dict[str, str] = {}

        async def accept(self) -> None:
            pass

        async def receive_text(self) -> str:
            raise RuntimeError("something the handler doesn't expect")

    monkeypatch.setattr(settings, "auth_enabled", False)
    await handler(Socket())

    await asyncio.wait_for(aborted.wait(), MARGIN)


@pytest.mark.parametrize("handler", [endpoint.ws_events, endpoint.ws_notifications], ids=["events", "notifications"])
async def test_a_handler_that_ends_with_no_transport_to_reach_says_so(monkeypatch, caplog, handler):
    """Under another ASGI server or uvicorn's trace logging: nothing here can end that connection, and the log is the only place to say it."""

    class Socket:
        scope: dict[str, Any] = {}
        query_params: dict[str, str] = {}

        async def accept(self) -> None:
            pass

        async def receive_text(self) -> str:
            raise RuntimeError("something the handler doesn't expect")

    monkeypatch.setattr(settings, "auth_enabled", False)
    with caplog.at_level(logging.WARNING):
        await handler(Socket())

    assert "can't be reached" in caplog.text


async def test_another_workers_deactivation_ends_a_connection_that_never_reads(site, monkeypatch):
    """The tick finds it, with the client's buffer full. The tick is held until then, or it could get to the ping first."""
    monkeypatch.setattr(ws_events, "SEND_WAIT_SECONDS", 60.0, raising=False)
    monkeypatch.setattr(endpoint, "PING_INTERVAL_SECONDS", 0.1)
    plain_check, ready = endpoint._login_still_good, asyncio.Event()

    async def check_when_ready(login) -> bool:
        await ready.wait()
        return await plain_check(login)

    monkeypatch.setattr(endpoint, "_login_still_good", check_when_ready)
    tenant = _tenant()
    user_id, token = await _user(tenant)
    frozen = await _silent_client(site.port, token)
    await asyncio.wait_for(_bus_holds(tenant, 1), MARGIN)
    publish = await _a_send_waiting(tenant)
    await auth_storage.deactivate_user(user_id, tenant)  # no close_user: that's this process's
    ready.set()

    await asyncio.wait_for(_bus_holds(tenant, 0), BOUND + MARGIN)
    await asyncio.wait_for(publish, BOUND + MARGIN)  # only the connection ending stops it, as above
    await asyncio.wait_for(_read_until_it_ends(frozen), MARGIN)
    frozen.close()


# --- the real app -----------------------------------------------------------------------------


async def test_on_the_real_app_deactivating_answers_at_once_and_ends_a_frozen_connection(auth_on, monkeypatch):
    monkeypatch.setattr(ws_events, "SEND_WAIT_SECONDS", 60.0, raising=False)
    tenant = _tenant()
    user_id, token = await _user(tenant)
    _, admin_token = await _user(tenant, Role.ADMIN)
    async for served in _serve(main_app, "auto"):
        frozen = await _silent_client(served.port, token)
        await asyncio.wait_for(_bus_holds(tenant, 1), MARGIN)
        socket_on_the_bus: WebSocket = next(ws for ws, held in event_bus._clients.items() if held == tenant)
        assert transport_of(socket_on_the_bus) is not None
        publish = await _a_send_waiting(tenant)

        answer = await asyncio.wait_for(served.http.post(
            f"/api/team/users/{user_id}/deactivate", headers={"Authorization": f"Bearer {admin_token}"},
        ), MARGIN)
        assert answer.status_code == 200, answer.text

        await asyncio.wait_for(publish, BOUND + MARGIN)
        await asyncio.wait_for(_read_until_it_ends(frozen), MARGIN)
        frozen.close()
