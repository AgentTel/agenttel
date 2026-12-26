"""The WebSocket's one-time tickets: issued signed in, kept as a hash, taken once, gone in 30 seconds.

    POST /api/auth/ws-ticket, signed in ──▶ { ticket, expires_in: 30 }, its SHA-256 kept with the login
    the same, with a key or no login ─────▶ 403 / 401
    the store can't answer ────────────────▶ 503, never a ticket
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import uuid

import pytest
import redis.asyncio as aioredis
from httpx import ASGITransport, AsyncClient

from agenttel_server.auth import ws_tickets
from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import APIKeyCreate, Role, UserCreate
from agenttel_server.auth.storage import auth_storage
from agenttel_server.auth.ws_tickets import (
    MemoryTicketStore,
    RedisTicketStore,
    TicketStoreUnavailableError,
    WsTicket,
)
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.main import app
from agenttel_server.platform.redis_client import redis_client


def _sha(ticket: str) -> str:
    return hashlib.sha256(ticket.encode()).hexdigest()


TICKET = WsTicket("a-user", "a-tenant", 1_900_000_000.0)


# --- in memory -----------------------------------------------------------------------------------


async def test_a_memory_ticket_is_taken_once():
    store = MemoryTicketStore()
    await store.put("d", TICKET, 30)

    assert await store.take("d") == TICKET
    assert await store.take("d") is None


async def test_a_memory_ticket_is_gone_once_its_time_is_up():
    clock = [100.0]
    store = MemoryTicketStore(clock=lambda: clock[0])
    await store.put("early", TICKET, 30)
    await store.put("late", TICKET, 30)

    clock[0] += 29.9
    assert await store.take("early") == TICKET
    clock[0] += 0.1
    assert await store.take("late") is None


async def test_memory_drops_expired_tickets_as_new_ones_come():
    """Tickets nobody redeems don't pile up in a long-running process."""
    clock = [0.0]
    store = MemoryTicketStore(clock=lambda: clock[0])
    for n in range(5):
        await store.put(f"d{n}", TICKET, 30)
    clock[0] += 31

    await store.put("new", TICKET, 30)

    assert len(store) == 1


async def test_two_takes_of_one_memory_ticket_at_once_get_it_once():
    store = MemoryTicketStore()
    await store.put("d", TICKET, 30)

    results = await asyncio.gather(store.take("d"), store.take("d"))

    assert sorted(results, key=lambda held: held is None) == [TICKET, None]


async def test_memory_keeps_a_ticket_that_hasnt_expired_behind_ones_that_have():
    clock = [0.0]
    store = MemoryTicketStore(clock=lambda: clock[0])
    await store.put("old", TICKET, 30)
    clock[0] += 20
    await store.put("newer", TICKET, 30)
    clock[0] += 15  # "old" is past its 30 seconds, "newer" isn't

    await store.put("newest", TICKET, 30)

    assert list(store._tickets) == ["newer", "newest"]
    assert await store.take("newer") == TICKET


async def test_an_issued_ticket_is_redeemed_once_and_only_its_hash_is_kept():
    store = MemoryTicketStore()
    ws_tickets.use_ticket_store(store)

    ticket = await ws_tickets.issue_ticket("u1", "t1", 1_900_000_000.0)

    assert len(ticket) >= 43
    assert list(store._tickets) == [_sha(ticket)]
    assert ticket not in repr(store._tickets)
    assert await ws_tickets.redeem_ticket(ticket) == WsTicket("u1", "t1", 1_900_000_000.0)
    assert await ws_tickets.redeem_ticket(ticket) is None


async def test_each_ticket_is_new():
    tickets = {await ws_tickets.issue_ticket("u1", "t1", None) for _ in range(20)}
    assert len(tickets) == 20


@pytest.mark.parametrize("ticket", ["", "x" * 10_000])
async def test_an_empty_or_huge_ticket_is_no_ticket(ticket):
    class Untouched:
        async def take(self, digest: str):
            raise AssertionError("not looked up")

    ws_tickets.use_ticket_store(Untouched())
    assert await ws_tickets.redeem_ticket(ticket) is None


# --- in Redis ------------------------------------------------------------------------------------


@pytest.fixture
async def redis_conn():
    """A client of the test session's Redis of its own: the shared one is connected and closed by other tests."""
    client = aioredis.from_url(settings.redis_url, decode_responses=True)
    yield client
    async for key in client.scan_iter(match="agenttel:ws-ticket:*"):
        await client.delete(key)
    await client.aclose()


async def test_a_ticket_one_worker_issues_another_redeems_once(redis_conn):
    issuer = RedisTicketStore(lambda: redis_conn)
    other = aioredis.from_url(settings.redis_url, decode_responses=True)
    try:
        redeemer = RedisTicketStore(lambda: other)
        digest = uuid.uuid4().hex
        await issuer.put(digest, TICKET, 30)

        assert await redeemer.take(digest) == TICKET
        assert await issuer.take(digest) is None
        assert await redeemer.take(digest) is None
    finally:
        await other.aclose()


async def test_two_workers_redeeming_one_ticket_at_once_get_it_once(redis_conn):
    other = aioredis.from_url(settings.redis_url, decode_responses=True)
    try:
        worker_a, worker_b = RedisTicketStore(lambda: redis_conn), RedisTicketStore(lambda: other)
        digest = uuid.uuid4().hex
        await worker_a.put(digest, TICKET, 30)
        await other.ping()  # both connected already, so neither take waits on a connect while the other runs

        results = await asyncio.gather(worker_a.take(digest), worker_b.take(digest))

        assert sorted(results, key=lambda held: held is None) == [TICKET, None]
    finally:
        await other.aclose()


async def test_redis_keeps_the_hash_and_the_login_for_30_seconds_and_never_the_ticket(redis_conn):
    ws_tickets.use_ticket_store(RedisTicketStore(lambda: redis_conn))

    ticket = await ws_tickets.issue_ticket("u1", "t1", 1_900_000_000.0, 2)

    key = f"agenttel:ws-ticket:{_sha(ticket)}"
    assert 0 < await redis_conn.ttl(key) <= ws_tickets.TICKET_TTL_SECONDS
    kept = await redis_conn.get(key)
    assert json.loads(kept) == {"user_id": "u1", "tenant_id": "t1", "login_expires_at": 1_900_000_000.0, "token_version": 2}
    assert ticket not in kept
    assert [k async for k in redis_conn.scan_iter(match="agenttel:ws-ticket:*")] == [key]
    assert await ws_tickets.redeem_ticket(ticket) == WsTicket("u1", "t1", 1_900_000_000.0, 2)
    assert await redis_conn.exists(key) == 0


async def test_a_ticket_kept_before_token_versions_reads_as_version_0(redis_conn):
    """A ticket an older server put in Redis, in the 30 seconds around an upgrade, has no token_version."""
    ws_tickets.use_ticket_store(RedisTicketStore(lambda: redis_conn))
    await redis_conn.set("agenttel:ws-ticket:" + _sha("old"), json.dumps(
        {"user_id": "u1", "tenant_id": "t1", "login_expires_at": 1_900_000_000.0}), ex=30)
    assert await ws_tickets.redeem_ticket("old") == WsTicket("u1", "t1", 1_900_000_000.0, 0)


class _Down:
    async def set(self, *args, **kwargs):
        raise ConnectionError("Redis went away")

    async def getdel(self, *args, **kwargs):
        raise ConnectionError("Redis went away")


@pytest.mark.parametrize("client", [_Down, lambda: None], ids=["errors", "gone"])
async def test_a_redis_that_cant_answer_fails_closed(client):
    store = RedisTicketStore(client)
    with pytest.raises(TicketStoreUnavailableError):
        await store.put("d", TICKET, 30)
    with pytest.raises(TicketStoreUnavailableError):
        await store.take("d")


async def test_redis_is_picked_when_connected_and_memory_otherwise(monkeypatch, caplog):
    monkeypatch.setattr(redis_client, "_client", object())
    assert isinstance(ws_tickets.create_ticket_store(), RedisTicketStore)
    monkeypatch.setattr(redis_client, "_client", None)
    monkeypatch.setattr(settings, "redis_url", "")
    with caplog.at_level(logging.WARNING, logger=ws_tickets.__name__):
        assert isinstance(ws_tickets.create_ticket_store(), MemoryTicketStore)
    assert caplog.records == []


async def test_a_redis_url_that_cant_be_used_leaves_tickets_in_memory_and_says_so(monkeypatch, caplog):
    """REDIS_URL set, but no client kept (no redis package, a URL that can't be parsed). Each worker then
    keeps its own: one that didn't issue a ticket refuses it, and the client asks again. A Redis that is
    only down at startup keeps its client, and tickets wait for it (test_redis_reconnect.py)."""
    monkeypatch.setattr(redis_client, "_client", None)
    monkeypatch.setattr(settings, "redis_url", "redis://redis:6379/0")

    with caplog.at_level(logging.WARNING, logger=ws_tickets.__name__):
        assert isinstance(ws_tickets.create_ticket_store(), MemoryTicketStore)

    assert [r.levelno for r in caplog.records] == [logging.WARNING]
    assert "another worker refuses them" in caplog.records[0].getMessage()


async def test_once_picked_a_redis_that_goes_is_never_swapped_for_memory(monkeypatch):
    """Mid-run, a ticket issued in Redis must not be looked for in one worker's memory, nor one issued there."""
    monkeypatch.setattr(redis_client, "_client", _Down())
    ws_tickets.use_ticket_store(None)
    assert isinstance(ws_tickets.ticket_store(), RedisTicketStore)

    monkeypatch.setattr(redis_client, "_client", None)

    assert isinstance(ws_tickets.ticket_store(), RedisTicketStore)
    with pytest.raises(TicketStoreUnavailableError):
        await ws_tickets.issue_ticket("u1", "t1", None)


# --- POST /api/auth/ws-ticket --------------------------------------------------------------------


@pytest.fixture
async def http(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    await auth_storage.initialize(storage.db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


async def _signed_in(tenant: str | None = None, token_tenant: str | None = None):
    tenant = tenant or f"t-{uuid.uuid4().hex[:8]}"
    name = f"u{uuid.uuid4().hex[:10]}"
    user = await auth_storage.create_user(UserCreate(
        username=name, password="a-test-password-1", email=f"{name}@test.local", role=Role.VIEWER, tenant_id=tenant,
    ))
    token = JWTManager(settings.jwt_secret_key).create_access_token(user.id, name, "viewer", token_tenant or tenant)
    return user, token


async def test_a_signed_in_user_gets_a_ticket_for_their_login(http):
    store = MemoryTicketStore()
    ws_tickets.use_ticket_store(store)
    user, token = await _signed_in()

    answer = await http.post("/api/auth/ws-ticket", headers={"Authorization": f"Bearer {token}"})

    assert answer.status_code == 200
    assert answer.headers["cache-control"] == "no-store"
    body = answer.json()
    assert body["error"] is None
    assert body["data"]["expires_in"] == 30
    ticket = body["data"]["ticket"]
    exp = JWTManager(settings.jwt_secret_key).verify_token(token)["exp"]
    assert list(store._tickets) == [_sha(ticket)]
    assert store._tickets[_sha(ticket)][1] == WsTicket(user.id, user.tenant_id, float(exp))


async def test_the_tickets_tenant_is_the_users_not_the_tokens(http):
    user, token = await _signed_in(token_tenant="another-tenant")

    ticket = (await http.post("/api/auth/ws-ticket", headers={"Authorization": f"Bearer {token}"})).json()["data"]["ticket"]

    assert (await ws_tickets.redeem_ticket(ticket)).tenant_id == user.tenant_id


async def test_a_ticket_needs_a_login(http):
    answer = await http.post("/api/auth/ws-ticket")
    assert answer.status_code == 401
    assert (await http.post("/api/auth/ws-ticket", headers={"Authorization": "Bearer not-a-token"})).status_code == 401


async def test_an_expired_login_gets_no_ticket(http):
    user, _ = await _signed_in()
    expired = JWTManager(settings.jwt_secret_key, access_token_expire_minutes=-1).create_access_token(
        user.id, user.username, "viewer", user.tenant_id,
    )
    assert (await http.post("/api/auth/ws-ticket", headers={"Authorization": f"Bearer {expired}"})).status_code == 401


async def test_a_deactivated_user_gets_no_ticket(http):
    user, token = await _signed_in()
    await auth_storage.deactivate_user(user.id, user.tenant_id)
    assert (await http.post("/api/auth/ws-ticket", headers={"Authorization": f"Bearer {token}"})).status_code == 401


async def test_a_key_gets_no_ticket(http):
    """A socket ends with its login, and a key has no end: only a person signed in opens one."""
    user, _ = await _signed_in()
    _, raw_key = await auth_storage.create_api_key(user.id, APIKeyCreate(name="k", role=Role.VIEWER))

    answer = await http.post("/api/auth/ws-ticket", headers={"X-API-Key": raw_key})

    assert answer.status_code == 403
    assert answer.json()["error"]["code"] == "forbidden_role"


async def test_a_store_that_cant_answer_issues_no_ticket(http):
    ws_tickets.use_ticket_store(RedisTicketStore(lambda: _Down()))
    _, token = await _signed_in()

    answer = await http.post("/api/auth/ws-ticket", headers={"Authorization": f"Bearer {token}"})

    assert answer.status_code == 503
    assert "Couldn't issue a ticket" in answer.text


async def test_with_auth_off_a_ticket_is_still_given(monkeypatch):
    """A browser with a token left from before still connects: the socket reads no ticket with auth off."""
    monkeypatch.setattr(settings, "auth_enabled", False)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        answer = await client.post("/api/auth/ws-ticket", headers={"Authorization": "Bearer left-from-before"})
    assert answer.status_code == 200
    assert (await ws_tickets.redeem_ticket(answer.json()["data"]["ticket"])).login_expires_at is None


async def test_in_a_read_only_demo_a_signed_in_user_gets_a_ticket_and_a_visitor_none(http, monkeypatch):
    monkeypatch.setattr(settings, "read_only_demo", True)
    _, token = await _signed_in()

    signed_in = await http.post("/api/auth/ws-ticket", headers={"Authorization": f"Bearer {token}"})
    visitor = await http.post("/api/auth/ws-ticket")

    assert signed_in.status_code == 200
    assert visitor.status_code == 401
    assert "read_only_demo" not in visitor.text
