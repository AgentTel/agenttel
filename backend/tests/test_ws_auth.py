"""A websocket's login is checked as a request's is: the user is looked up when it connects."""

from __future__ import annotations

import asyncio
import json
import uuid

import pytest
from httpx import ASGITransport, AsyncClient

from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import Role, UserCreate
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.main import app
from agenttel_server.ws import endpoint
from agenttel_server.ws import events as ws_events
from agenttel_server.ws.endpoint import _verify_ws_token
from agenttel_server.ws.events import event_bus


@pytest.fixture
async def auth_on(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    await auth_storage.initialize(storage.db)


async def _user(tenant: str):
    name = f"u{uuid.uuid4().hex[:10]}"
    user = await auth_storage.create_user(UserCreate(
        username=name, password="a-test-password-1", email=f"{name}@test.local", role=Role.VIEWER, tenant_id=tenant,
    ))
    return user, JWTManager(settings.jwt_secret_key).create_access_token(user.id, name, Role.VIEWER.value, tenant)


async def test_an_active_users_token_gets_their_tenant(auth_on):
    tenant = f"t-{uuid.uuid4().hex[:8]}"
    _, token = await _user(tenant)
    assert (await _verify_ws_token(token)).tenant_id == tenant


async def test_a_deactivated_users_token_is_refused(auth_on):
    user, token = await _user(f"t-{uuid.uuid4().hex[:8]}")
    await auth_storage.deactivate_user(user.id, user.tenant_id)
    assert await _verify_ws_token(token) is None


async def test_a_token_for_a_user_who_doesnt_exist_is_refused(auth_on):
    token = JWTManager(settings.jwt_secret_key).create_access_token("nobody", "nobody", "admin", "someone-elses-tenant")
    assert await _verify_ws_token(token) is None


async def test_the_tenant_is_the_users_not_the_tokens(auth_on):
    tenant = f"t-{uuid.uuid4().hex[:8]}"
    user, _ = await _user(tenant)
    token = JWTManager(settings.jwt_secret_key).create_access_token(user.id, user.username, "viewer", "another-tenant")
    assert (await _verify_ws_token(token)).tenant_id == tenant


async def test_a_bad_token_is_refused(auth_on):
    assert await _verify_ws_token("not-a-token") is None


# --- an open socket ------------------------------------------------------------------------------


class _Socket:
    """/ws/events or /ws/notifications driven directly, as an ASGI server would."""

    def __init__(self, path: str, token: str) -> None:
        self.to_app: asyncio.Queue = asyncio.Queue()
        self.sent: asyncio.Queue = asyncio.Queue()
        self.path = path
        self.token = token
        self.task: asyncio.Task | None = None

    async def open(self) -> dict:
        await self.to_app.put({"type": "websocket.connect"})
        scope = {
            "type": "websocket", "asgi": {"version": "3.0"}, "path": self.path, "raw_path": self.path.encode(),
            "query_string": f"token={self.token}".encode(), "headers": [], "subprotocols": [],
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
    user, token = await _user(tenant)
    admin = await _admin(tenant)
    socket = _Socket("/ws/events", token)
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
    user, token = await _user(tenant)
    admin = await _admin(tenant)
    socket = _Socket("/ws/notifications", token)
    assert (await socket.open())["type"] == "websocket.accept"

    assert (await http.post(f"/api/team/users/{user.id}/deactivate", headers=admin)).status_code == 200

    assert (await socket.next_close())["code"] == 4001
    await socket.shut()
    assert user.id not in event_bus._users.values()


async def test_a_notification_socket_gets_no_events_and_is_forgotten_when_it_goes(auth_on):
    tenant = f"t-{uuid.uuid4().hex[:8]}"
    user, token = await _user(tenant)
    socket = _Socket("/ws/notifications", token)
    assert (await socket.open())["type"] == "websocket.accept"
    assert user.id in event_bus._users.values()

    await event_bus.publish("probe", {"n": "x"}, tenant_id=tenant)

    assert socket.sent.empty()
    await socket.shut()
    assert user.id not in event_bus._users.values()


async def test_deactivating_someone_leaves_a_teammates_socket_open(http):
    tenant = f"t-{uuid.uuid4().hex[:8]}"
    user, token = await _user(tenant)
    _, teammates = await _user(tenant)
    admin = await _admin(tenant)
    socket, teammate = _Socket("/ws/events", token), _Socket("/ws/events", teammates)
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
    user, token = await _user(f"t-{uuid.uuid4().hex[:8]}")
    socket = _Socket(path, token)
    await socket.open()

    await auth_storage.deactivate_user(user.id, user.tenant_id)

    assert (await socket.next_close())["code"] == 4001
    await socket.shut()


async def test_the_tick_closes_a_socket_whose_token_has_expired(auth_on, monkeypatch):
    monkeypatch.setattr(endpoint, "PING_INTERVAL_SECONDS", 0.2)
    user, _ = await _user(f"t-{uuid.uuid4().hex[:8]}")
    # A real token with a second or two left: pings while it's good, and closed once it isn't.
    token = JWTManager(settings.jwt_secret_key, access_token_expire_minutes=2 / 60).create_access_token(
        user.id, user.username, "viewer", user.tenant_id,
    )
    socket = _Socket("/ws/events", token)
    await socket.open()
    assert json.loads((await socket.next())["text"])["type"] == "ping"

    assert (await socket.next_close())["code"] == 4001
    await socket.shut()


async def test_a_token_that_has_really_expired_fails_the_check(auth_on):
    user, _ = await _user(f"t-{uuid.uuid4().hex[:8]}")
    expired = JWTManager(settings.jwt_secret_key, access_token_expire_minutes=-1).create_access_token(
        user.id, user.username, "viewer", user.tenant_id,
    )
    assert await _verify_ws_token(expired) is None


async def test_a_client_that_keeps_talking_is_still_checked(auth_on, monkeypatch):
    """The tick isn't only when the client goes quiet, or sending something every few seconds would dodge it."""
    monkeypatch.setattr(endpoint, "PING_INTERVAL_SECONDS", 0.05)
    user, token = await _user(f"t-{uuid.uuid4().hex[:8]}")
    socket = _Socket("/ws/events", token)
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
    user, token = await _user(f"t-{uuid.uuid4().hex[:8]}")
    socket = _Socket("/ws/events", token)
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
    socket = _Socket("/ws/events", "")
    await socket.open()

    assert json.loads((await socket.next())["text"])["type"] == "ping"
    await socket.shut()
