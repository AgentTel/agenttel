"""A websocket's login is checked as a request's is: the user is looked up when it connects, and on every tick.

A socket opens with a one-time ticket (auth/ws_tickets.py), and keeps the login it was issued for.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from urllib.parse import urlencode

import pytest
from httpx import ASGITransport, AsyncClient

from agenttel_server.auth import ws_tickets
from agenttel_server.auth.dependencies import PLATFORM_TENANT
from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import Role, UserCreate, UserResponse
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.main import app
from agenttel_server.ws import endpoint
from agenttel_server.ws import events as ws_events
from agenttel_server.ws.events import event_bus


@pytest.fixture
async def auth_on(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    await auth_storage.initialize(storage.db)


async def _user(tenant: str) -> tuple[UserResponse, str]:
    name = f"u{uuid.uuid4().hex[:10]}"
    user = await auth_storage.create_user(UserCreate(
        username=name, password="a-test-password-1", email=f"{name}@test.local", role=Role.VIEWER, tenant_id=tenant,
    ))
    return user, JWTManager(settings.jwt_secret_key).create_access_token(user.id, name, Role.VIEWER.value, tenant)


async def _ticket(user: UserResponse, tenant: str | None = None, login_left: float = 3600) -> str:
    """A ticket as POST /api/auth/ws-ticket issues one, for a login with this long left."""
    return await ws_tickets.issue_ticket(user.id, tenant or user.tenant_id, time.time() + login_left)


# --- an open socket ------------------------------------------------------------------------------


class _Socket:
    """/ws/events or /ws/notifications driven directly, as an ASGI server would."""

    def __init__(self, path: str, ticket: str | None = None, **query: str) -> None:
        self.to_app: asyncio.Queue = asyncio.Queue()
        self.sent: asyncio.Queue = asyncio.Queue()
        self.path = path
        self.query = urlencode({**({"ticket": ticket} if ticket is not None else {}), **query})
        self.task: asyncio.Task | None = None

    async def open(self) -> dict:
        await self.to_app.put({"type": "websocket.connect"})
        scope = {
            "type": "websocket", "asgi": {"version": "3.0"}, "path": self.path, "raw_path": self.path.encode(),
            "query_string": self.query.encode(), "headers": [], "subprotocols": [],
            "server": ("t", 80), "client": ("127.0.0.1", 1), "scheme": "ws", "root_path": "",
            "http_version": "1.1", "extensions": {}, "state": {},
        }
        self.task = asyncio.create_task(app(scope, self.to_app.get, self.sent.put))
        return await self.next()

    async def next(self) -> dict:
        return await asyncio.wait_for(self.sent.get(), 5)

    async def next_close(self) -> dict:
        while True:
            message = await self.next()
            if message["type"] == "websocket.close":
                return message

    async def shut(self) -> None:
        await self.to_app.put({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(self.task, 5)


async def _refused(socket: _Socket) -> dict:
    """The socket was closed before it was accepted (an HTTP 403 to a real client), with what it said."""
    first = await socket.open()
    await socket.shut()
    assert first["type"] == "websocket.close", first
    return first


# --- signing in with a ticket --------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/ws/events", "/ws/notifications"])
async def test_a_ticket_opens_its_users_socket(auth_on, path):
    user, _ = await _user(f"t-{uuid.uuid4().hex[:8]}")
    socket = _Socket(path, await _ticket(user))
    assert (await socket.open())["type"] == "websocket.accept"
    assert user.id in event_bus._users.values()
    await socket.shut()


async def test_a_ticket_from_the_api_opens_the_socket_once(http):
    user, token = await _user(f"t-{uuid.uuid4().hex[:8]}")
    answer = await http.post("/api/auth/ws-ticket", headers={"Authorization": f"Bearer {token}"})
    ticket = answer.json()["data"]["ticket"]
    assert token not in ticket

    socket = _Socket("/ws/events", ticket)
    assert (await socket.open())["type"] == "websocket.accept"
    assert (await _refused(_Socket("/ws/events", ticket)))["code"] == 4001
    await socket.shut()


async def test_a_ticket_gets_its_users_tenants_events_and_no_one_elses(auth_on):
    tenant, other = f"t-{uuid.uuid4().hex[:8]}", f"t-{uuid.uuid4().hex[:8]}"
    user, _ = await _user(tenant)
    socket = _Socket("/ws/events", await _ticket(user))
    assert (await socket.open())["type"] == "websocket.accept"

    await event_bus.publish("probe", {"n": "elsewhere"}, tenant_id=other)
    await event_bus.publish("probe", {"n": "theirs"}, tenant_id=tenant)

    assert "theirs" in (await socket.next())["text"]
    assert socket.sent.empty()
    await socket.shut()


async def test_a_ticket_opens_one_socket_only(auth_on):
    user, _ = await _user(f"t-{uuid.uuid4().hex[:8]}")
    ticket = await _ticket(user)
    first = _Socket("/ws/events", ticket)
    assert (await first.open())["type"] == "websocket.accept"

    again = await _refused(_Socket("/ws/events", ticket))

    assert (again["code"], again["reason"]) == (4001, "Invalid or expired token")
    await first.shut()


async def test_two_sockets_opened_at_once_with_one_ticket_get_one_socket(auth_on):
    user, _ = await _user(f"t-{uuid.uuid4().hex[:8]}")
    ticket = await _ticket(user)
    both = (_Socket("/ws/events", ticket), _Socket("/ws/events", ticket))

    first = await asyncio.gather(*(socket.open() for socket in both))

    assert sorted((m["type"], m.get("code")) for m in first) == [("websocket.accept", None), ("websocket.close", 4001)]
    for socket in both:
        await socket.shut()


async def test_without_a_ticket_the_socket_is_refused(auth_on):
    refused = await _refused(_Socket("/ws/events"))
    assert (refused["code"], refused["reason"]) == (4001, "Authentication required")


async def test_an_unknown_ticket_is_refused(auth_on):
    refused = await _refused(_Socket("/ws/events", "not-a-ticket"))
    assert (refused["code"], refused["reason"]) == (4001, "Invalid or expired token")


@pytest.mark.parametrize("demo", [False, True])
async def test_a_login_in_the_url_is_refused_and_never_read(auth_on, monkeypatch, demo):
    """The old way in: a valid JWT in ?token= opens nothing, not even a demo visitor's socket."""
    monkeypatch.setattr(settings, "read_only_demo", demo)
    user, token = await _user(f"t-{uuid.uuid4().hex[:8]}")
    looked_up: list[str] = []
    real = auth_storage.get_user_by_id

    async def watched(user_id: str):
        looked_up.append(user_id)
        return await real(user_id)

    monkeypatch.setattr(auth_storage, "get_user_by_id", watched)

    for socket in (_Socket("/ws/events", token=token), _Socket("/ws/events", await _ticket(user), token=token)):
        refused = await _refused(socket)
        assert (refused["code"], refused["reason"]) == (4001, "Invalid or expired token")
    assert looked_up == []


async def test_a_jwt_given_as_the_ticket_is_an_unknown_ticket(auth_on):
    _, token = await _user(f"t-{uuid.uuid4().hex[:8]}")
    refused = await _refused(_Socket("/ws/events", token))
    assert refused["code"] == 4001


async def test_a_ticket_past_its_30_seconds_is_refused(auth_on):
    clock = [1000.0]
    ws_tickets.use_ticket_store(ws_tickets.MemoryTicketStore(clock=lambda: clock[0]))
    user, _ = await _user(f"t-{uuid.uuid4().hex[:8]}")
    ticket = await _ticket(user)

    clock[0] += ws_tickets.TICKET_TTL_SECONDS

    assert (await _refused(_Socket("/ws/events", ticket)))["code"] == 4001


async def test_a_ticket_whose_login_has_ended_is_refused(auth_on, monkeypatch):
    t0 = 1_900_000_000.0
    user, _ = await _user(f"t-{uuid.uuid4().hex[:8]}")
    ticket = await ws_tickets.issue_ticket(user.id, user.tenant_id, t0 + 10)
    monkeypatch.setattr(endpoint, "_now", lambda: t0 + 10)

    assert (await _refused(_Socket("/ws/events", ticket)))["code"] == 4001


async def test_a_deactivated_users_ticket_is_refused(auth_on):
    user, _ = await _user(f"t-{uuid.uuid4().hex[:8]}")
    ticket = await _ticket(user)
    await auth_storage.deactivate_user(user.id, user.tenant_id)

    assert (await _refused(_Socket("/ws/events", ticket)))["code"] == 4001


async def test_a_ticket_for_a_user_who_doesnt_exist_is_refused(auth_on):
    ticket = await ws_tickets.issue_ticket("nobody", "someone-elses-tenant", time.time() + 3600)
    assert (await _refused(_Socket("/ws/events", ticket)))["code"] == 4001


async def test_a_ticket_for_another_tenant_than_its_users_is_refused(auth_on):
    """A ticket can't open another tenant's events: the tenant must still be its user's."""
    user, _ = await _user(f"t-{uuid.uuid4().hex[:8]}")
    ticket = await _ticket(user, tenant=f"t-{uuid.uuid4().hex[:8]}")
    assert (await _refused(_Socket("/ws/events", ticket)))["code"] == 4001


async def test_a_ticket_issued_with_auth_off_opens_nothing_once_it_is_on(auth_on):
    user, _ = await _user(f"t-{uuid.uuid4().hex[:8]}")
    ticket = await ws_tickets.issue_ticket(user.id, user.tenant_id, None)
    assert (await _refused(_Socket("/ws/events", ticket)))["code"] == 4001


async def test_a_store_that_cant_answer_refuses_the_socket(auth_on, monkeypatch):
    """Fail closed: a ticket nobody could check opens nothing, and isn't looked for anywhere else."""
    user, _ = await _user(f"t-{uuid.uuid4().hex[:8]}")
    ticket = await _ticket(user)

    class Down:
        async def take(self, digest: str):
            raise ws_tickets.TicketStoreUnavailableError("Redis went away")

    ws_tickets.use_ticket_store(Down())
    assert (await _refused(_Socket("/ws/events", ticket)))["code"] == 4001


async def test_a_read_only_demo_visitor_needs_no_ticket(auth_on, monkeypatch):
    monkeypatch.setattr(settings, "read_only_demo", True)
    watching = sum(1 for tenant in event_bus._clients.values() if tenant == PLATFORM_TENANT)
    socket = _Socket("/ws/events")
    assert (await socket.open())["type"] == "websocket.accept"
    assert sum(1 for tenant in event_bus._clients.values() if tenant == PLATFORM_TENANT) == watching + 1
    await socket.shut()


async def test_in_a_read_only_demo_a_bad_ticket_is_still_refused(auth_on, monkeypatch):
    monkeypatch.setattr(settings, "read_only_demo", True)
    assert (await _refused(_Socket("/ws/events", "not-a-ticket")))["code"] == 4001


async def test_without_auth_a_socket_needs_no_ticket_and_reads_none(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", False)

    class Untouched:
        async def take(self, digest: str):
            raise AssertionError("no ticket is read with auth off")

    ws_tickets.use_ticket_store(Untouched())
    socket = _Socket("/ws/events", "anything")
    assert (await socket.open())["type"] == "websocket.accept"
    await socket.shut()


@pytest.fixture
async def http(auth_on):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


async def _admin(tenant: str) -> dict[str, str]:
    name = f"u{uuid.uuid4().hex[:10]}"
    user = await auth_storage.create_user(UserCreate(
        username=name, password="a-test-password-1", email=f"{name}@test.local", role=Role.ADMIN, tenant_id=tenant,
    ))
    token = JWTManager(settings.jwt_secret_key).create_access_token(user.id, name, Role.ADMIN.value, tenant)
    return {"Authorization": f"Bearer {token}"}


async def test_deactivating_someone_closes_their_open_socket_at_once(http):
    tenant = f"t-{uuid.uuid4().hex[:8]}"
    user, _ = await _user(tenant)
    admin = await _admin(tenant)
    socket = _Socket("/ws/events", await _ticket(user))
    assert (await socket.open())["type"] == "websocket.accept"
    await event_bus.publish("probe", {"n": "before"}, tenant_id=tenant)
    assert "before" in (await socket.next())["text"]

    assert (await http.post(f"/api/team/users/{user.id}/deactivate", headers=admin)).status_code == 200

    closed = await socket.next_close()
    assert closed["code"] == 4001
    await event_bus.publish("probe", {"n": "after"}, tenant_id=tenant)
    assert socket.sent.empty()
    await socket.shut()


class _StalledClient:
    """A socket whose client never answers a close: ``close`` waits until the wait is called off."""

    def __init__(self) -> None:
        self.asked = asyncio.Event()
        self.called_off = asyncio.Event()

    async def close(self, code: int, reason: str) -> None:
        self.asked.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.called_off.set()
            raise


class _PromptClient:
    def __init__(self) -> None:
        self.closed: list[int] = []

    async def close(self, code: int, reason: str) -> None:
        self.closed.append(code)


async def test_deactivating_someone_doesnt_wait_on_a_client_that_never_answers(http):
    tenant = f"t-{uuid.uuid4().hex[:8]}"
    user, _ = await _user(tenant)
    admin = await _admin(tenant)
    stalled = _StalledClient()
    event_bus.connect(stalled, tenant_id=tenant, user_id=user.id)

    answer = await asyncio.wait_for(http.post(f"/api/team/users/{user.id}/deactivate", headers=admin), 2)

    assert answer.status_code == 200
    await asyncio.wait_for(stalled.asked.wait(), 2)
    await event_bus.publish("probe", {"n": "after"}, tenant_id=tenant)  # it's forgotten already: a send would raise
    closing = list(event_bus._closing)
    for task in closing:
        task.cancel()
    await asyncio.gather(*closing, return_exceptions=True)


async def test_a_close_nobody_answers_is_given_up_on_and_holds_up_no_other_socket(monkeypatch):
    monkeypatch.setattr(ws_events, "CLOSE_WAIT_SECONDS", 0.05)
    stalled, prompt = _StalledClient(), _PromptClient()
    event_bus.connect(stalled, tenant_id="t", user_id="the-user")
    event_bus.connect(prompt, tenant_id="t", user_id="the-user")

    closing = event_bus.close_user("the-user")

    assert closing in event_bus._closing  # a reference to it is kept, or it can be collected part way
    assert stalled not in event_bus._clients  # sent nothing more, from now
    await asyncio.wait_for(closing, 2)
    assert prompt.closed == [4001]
    assert stalled.called_off.is_set()
    assert closing not in event_bus._closing


async def test_closing_a_user_with_no_socket_starts_nothing():
    assert event_bus.close_user("nobody-at-all") is None


async def test_deactivating_someone_closes_their_notification_socket_at_once(http):
    tenant = f"t-{uuid.uuid4().hex[:8]}"
    user, _ = await _user(tenant)
    admin = await _admin(tenant)
    socket = _Socket("/ws/notifications", await _ticket(user))
    assert (await socket.open())["type"] == "websocket.accept"

    assert (await http.post(f"/api/team/users/{user.id}/deactivate", headers=admin)).status_code == 200

    assert (await socket.next_close())["code"] == 4001
    await socket.shut()
    assert user.id not in event_bus._users.values()


async def test_a_notification_socket_gets_no_events_and_is_forgotten_when_it_goes(auth_on):
    tenant = f"t-{uuid.uuid4().hex[:8]}"
    user, _ = await _user(tenant)
    socket = _Socket("/ws/notifications", await _ticket(user))
    assert (await socket.open())["type"] == "websocket.accept"
    assert user.id in event_bus._users.values()

    await event_bus.publish("probe", {"n": "x"}, tenant_id=tenant)

    assert socket.sent.empty()
    await socket.shut()
    assert user.id not in event_bus._users.values()


async def test_deactivating_someone_leaves_a_teammates_socket_open(http):
    tenant = f"t-{uuid.uuid4().hex[:8]}"
    user, _ = await _user(tenant)
    teammate_user, _ = await _user(tenant)
    admin = await _admin(tenant)
    socket = _Socket("/ws/events", await _ticket(user))
    teammate = _Socket("/ws/events", await _ticket(teammate_user))
    await socket.open()
    await teammate.open()

    await http.post(f"/api/team/users/{user.id}/deactivate", headers=admin)
    await socket.next_close()

    await event_bus.publish("probe", {"n": "after"}, tenant_id=tenant)
    assert "after" in (await teammate.next())["text"]
    await socket.shut()
    await teammate.shut()


@pytest.mark.parametrize("path", ["/ws/events", "/ws/notifications"])
async def test_the_tick_closes_a_socket_whose_user_was_deactivated_elsewhere(auth_on, monkeypatch, path):
    """Another worker's deactivation can't reach this process's sockets: the check on the tick does."""
    monkeypatch.setattr(endpoint, "PING_INTERVAL_SECONDS", 0.05)
    user, _ = await _user(f"t-{uuid.uuid4().hex[:8]}")
    socket = _Socket(path, await _ticket(user))
    await socket.open()

    await auth_storage.deactivate_user(user.id, user.tenant_id)

    assert (await socket.next_close())["code"] == 4001
    await socket.shut()


async def test_the_tick_closes_a_socket_when_its_login_ends(auth_on, monkeypatch):
    """The socket keeps the login its ticket came from: it pings while that's good, and closes once it isn't."""
    monkeypatch.setattr(endpoint, "PING_INTERVAL_SECONDS", 0.05)
    t0 = 1_900_000_000.0
    clock = [t0]
    monkeypatch.setattr(endpoint, "_now", lambda: clock[0])
    user, _ = await _user(f"t-{uuid.uuid4().hex[:8]}")
    socket = _Socket("/ws/events", await ws_tickets.issue_ticket(user.id, user.tenant_id, t0 + 60))
    await socket.open()
    assert json.loads((await socket.next())["text"])["type"] == "ping"

    clock[0] = t0 + 60  # the login's end

    assert (await socket.next_close())["code"] == 4001
    await socket.shut()


async def test_a_login_that_has_ended_closes_the_socket_though_the_store_cant_answer(auth_on, monkeypatch):
    """When it ends needs no lookup, so a database that's down doesn't keep an ended login's socket open."""
    monkeypatch.setattr(endpoint, "PING_INTERVAL_SECONDS", 0.05)
    t0 = 1_900_000_000.0
    clock = [t0]
    monkeypatch.setattr(endpoint, "_now", lambda: clock[0])
    user, _ = await _user(f"t-{uuid.uuid4().hex[:8]}")
    socket = _Socket("/ws/events", await ws_tickets.issue_ticket(user.id, user.tenant_id, t0 + 60))
    await socket.open()

    async def down(_user_id: str):
        raise ConnectionError("the database went away")

    monkeypatch.setattr(auth_storage, "get_user_by_id", down)
    clock[0] = t0 + 60  # the login's end

    assert (await socket.next_close())["code"] == 4001
    await socket.shut()


async def test_the_tick_closes_a_socket_whose_user_moved_to_another_tenant(auth_on, monkeypatch):
    monkeypatch.setattr(endpoint, "PING_INTERVAL_SECONDS", 0.05)
    user, _ = await _user(f"t-{uuid.uuid4().hex[:8]}")
    socket = _Socket("/ws/events", await _ticket(user))
    await socket.open()

    moved = user.model_copy(update={"tenant_id": f"t-{uuid.uuid4().hex[:8]}"})

    async def elsewhere(_user_id: str):
        return moved

    monkeypatch.setattr(auth_storage, "get_user_by_id", elsewhere)
    assert (await socket.next_close())["code"] == 4001
    await socket.shut()


async def test_a_client_that_keeps_talking_is_still_checked(auth_on, monkeypatch):
    """The tick isn't only when the client goes quiet, or sending something every few seconds would dodge it."""
    monkeypatch.setattr(endpoint, "PING_INTERVAL_SECONDS", 0.05)
    user, _ = await _user(f"t-{uuid.uuid4().hex[:8]}")
    socket = _Socket("/ws/events", await _ticket(user))
    await socket.open()
    await auth_storage.deactivate_user(user.id, user.tenant_id)

    async def chatter() -> None:
        while True:
            await socket.to_app.put({"type": "websocket.receive", "text": "hello"})
            await asyncio.sleep(0.005)

    talking = asyncio.create_task(chatter())
    try:
        assert (await socket.next_close())["code"] == 4001
    finally:
        talking.cancel()
    await socket.shut()


async def test_a_store_that_cant_answer_leaves_the_socket_open_until_the_next_tick(auth_on, monkeypatch):
    """4001 tells the client to stop reconnecting: a database blip mustn't sign everyone out."""
    monkeypatch.setattr(endpoint, "PING_INTERVAL_SECONDS", 0.05)
    user, _ = await _user(f"t-{uuid.uuid4().hex[:8]}")
    socket = _Socket("/ws/events", await _ticket(user))
    await socket.open()

    async def down(_user_id: str):
        raise ConnectionError("the database went away")

    real = auth_storage.get_user_by_id
    monkeypatch.setattr(auth_storage, "get_user_by_id", down)
    assert json.loads((await socket.next())["text"])["type"] == "ping"
    assert json.loads((await socket.next())["text"])["type"] == "ping"

    monkeypatch.setattr(auth_storage, "get_user_by_id", real)
    await auth_storage.deactivate_user(user.id, user.tenant_id)
    assert (await socket.next_close())["code"] == 4001
    await socket.shut()


async def test_without_auth_a_socket_stays_open_and_pings(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", False)
    monkeypatch.setattr(endpoint, "PING_INTERVAL_SECONDS", 0.05)
    socket = _Socket("/ws/events")
    await socket.open()

    assert json.loads((await socket.next())["text"])["type"] == "ping"
    await socket.shut()
