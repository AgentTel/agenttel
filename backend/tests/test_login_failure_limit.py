"""Signing in: guesses are limited per account and per client, and the clients behind the bundled nginx
each have their own request limit.

Behind nginx every request connects from the frontend container. The request limit for callers without
a login counted them all as that one address, so one client sending fast enough refused everyone's
sign-in. X-Forwarded-For is now read from a trusted proxy (TRUSTED_PROXIES) for that limit too.

Failed sign-ins are counted per account (ACCOUNT_FAILURES) and per client (CLIENT_FAILURES), and past
either the sign-in is refused with 429 before the password is checked. conftest's
fresh_login_failures starts each test with nothing counted, in this process's memory.
"""

from __future__ import annotations

import uuid

import pytest
from httpx import ASGITransport, AsyncClient

from agenttel_server.auth import login_failures
from agenttel_server.auth.models import Role, UserCreate
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.main import app
from agenttel_server.middleware.rate_limit import RateLimitMiddleware

PROXY = "172.30.0.5"
PASSWORD = "the-right-password-1"


@pytest.fixture
async def auth_on(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "trusted_proxies", PROXY, raising=False)
    await auth_storage.initialize(storage.db)


def _peer(address: str) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app, client=(address, 40000)), base_url="http://test")


def _limiter() -> RateLimitMiddleware:
    if app.middleware_stack is None:
        app.middleware_stack = app.build_middleware_stack()
    layer = app.middleware_stack
    while not isinstance(layer, RateLimitMiddleware):
        layer = layer.app
    return layer


async def _user() -> tuple[str, str]:
    name = f"u{uuid.uuid4().hex[:10]}"
    email = f"{name}@example.com"
    await auth_storage.create_user(UserCreate(
        username=name, email=email, password=PASSWORD, role=Role.VIEWER,
        tenant_id=f"lf-{uuid.uuid4().hex[:8]}",
    ))
    return name, email


async def _login(http: AsyncClient, username: str, password: str, client: str | None = None):
    headers = {"x-forwarded-for": client} if client else {}
    return await http.post("/api/auth/login", headers=headers, json={"username": username, "password": password})


# --- the request limit, per client behind the proxy -----------------------------------------------


async def test_clients_behind_the_proxy_each_have_their_own_request_limit(auth_on, monkeypatch):
    monkeypatch.setattr(_limiter(), "ip_rpm", 3)
    async with _peer(PROXY) as http:
        busy = [(await http.get("/api/auth/status", headers={"x-forwarded-for": "192.0.2.10"})).status_code
                for _ in range(4)]
        other = (await http.get("/api/auth/status", headers={"x-forwarded-for": "192.0.2.11"})).status_code
    assert busy == [200, 200, 200, 429]
    assert other == 200


async def test_a_client_that_is_not_a_trusted_proxy_cant_choose_its_address(auth_on, monkeypatch):
    monkeypatch.setattr(_limiter(), "ip_rpm", 3)
    async with _peer("192.0.2.30") as http:
        codes = [(await http.get("/api/auth/status", headers={"x-forwarded-for": f"198.51.100.{n}"})).status_code
                 for n in range(4)]
    assert codes == [200, 200, 200, 429]


# --- failed sign-ins per account ------------------------------------------------------------------


async def test_an_account_is_refused_after_its_failures_from_any_client(auth_on):
    name, _ = await _user()
    async with _peer(PROXY) as http:
        for n in range(login_failures.ACCOUNT_FAILURES):
            assert (await _login(http, name, "wrong-guess", f"192.0.2.{n + 1}")).status_code == 401
        refused = await _login(http, name, PASSWORD, "203.0.113.9")
    assert refused.status_code == 429
    assert int(refused.headers["retry-after"]) > 0
    assert "access_token" not in refused.text


async def test_other_accounts_still_sign_in(auth_on):
    guessed, _ = await _user()
    other, _ = await _user()
    async with _peer(PROXY) as http:
        for n in range(login_failures.ACCOUNT_FAILURES):
            await _login(http, guessed, "wrong-guess", f"192.0.2.{n + 1}")
        answer = await _login(http, other, PASSWORD, "192.0.2.200")
    assert answer.status_code == 200


async def test_the_email_and_the_username_count_as_one_account(auth_on):
    name, email = await _user()
    half = login_failures.ACCOUNT_FAILURES // 2
    async with _peer(PROXY) as http:
        for n in range(half):
            await _login(http, name, "wrong-guess", f"192.0.2.{n + 1}")
        for n in range(login_failures.ACCOUNT_FAILURES - half):
            await _login(http, email.upper(), "wrong-guess", f"192.0.2.{n + 50}")
        assert (await _login(http, name, PASSWORD, "192.0.2.201")).status_code == 429


async def test_signing_in_forgets_the_accounts_failures(auth_on):
    name, _ = await _user()
    async with _peer(PROXY) as http:
        for n in range(login_failures.ACCOUNT_FAILURES - 1):
            await _login(http, name, "wrong-guess", f"192.0.2.{n + 1}")
        assert (await _login(http, name, PASSWORD, "192.0.2.100")).status_code == 200
        for n in range(login_failures.ACCOUNT_FAILURES - 1):
            assert (await _login(http, name, "wrong-guess", f"192.0.2.{n + 1}")).status_code == 401
        assert (await _login(http, name, PASSWORD, "192.0.2.100")).status_code == 200


async def test_an_unknown_name_is_limited_as_an_account_is(auth_on):
    name = f"nobody-{uuid.uuid4().hex[:8]}"
    async with _peer(PROXY) as http:
        codes = [(await _login(http, name, "wrong-guess", f"192.0.2.{n + 1}")).status_code
                 for n in range(login_failures.ACCOUNT_FAILURES + 1)]
    assert codes == [401] * login_failures.ACCOUNT_FAILURES + [429]


# --- failed sign-ins per client -------------------------------------------------------------------


async def test_a_client_is_refused_after_its_failures_on_any_accounts(auth_on):
    name, _ = await _user()
    async with _peer(PROXY) as http:
        for n in range(login_failures.CLIENT_FAILURES):
            await _login(http, f"nobody-{n}-{uuid.uuid4().hex[:6]}", "wrong-guess", "192.0.2.77")
        from_it = await _login(http, name, PASSWORD, "192.0.2.77")
        from_another = await _login(http, name, PASSWORD, "192.0.2.78")
    assert from_it.status_code == 429
    assert from_another.status_code == 200


# --- shared between instances in Redis ------------------------------------------------------------


@pytest.fixture
async def redis_clients():
    import redis.asyncio as aioredis

    clients = [aioredis.from_url(settings.redis_url, decode_responses=True) for _ in range(2)]
    yield clients
    for client in clients:
        await client.aclose()


async def test_two_instances_share_one_count_in_redis(auth_on, monkeypatch, redis_clients):
    name, _ = await _user()
    instance_a, instance_b = redis_clients
    async with _peer(PROXY) as http:
        for n in range(login_failures.ACCOUNT_FAILURES):
            monkeypatch.setattr(login_failures, "_redis", lambda c=(instance_a if n % 2 else instance_b): c)
            assert (await _login(http, name, "wrong-guess", f"192.0.2.{n + 1}")).status_code == 401
        login_failures._memory.clear()  # only Redis remembers them now
        assert (await _login(http, name, PASSWORD, "192.0.2.150")).status_code == 429


class _BrokenRedis:
    def __getattr__(self, name):
        raise ConnectionError("gone")


async def test_without_an_answer_from_redis_this_process_counts(auth_on, monkeypatch):
    name, _ = await _user()
    monkeypatch.setattr(login_failures, "_redis", lambda: _BrokenRedis())
    async with _peer(PROXY) as http:
        codes = [(await _login(http, name, "wrong-guess", f"192.0.2.{n + 1}")).status_code
                 for n in range(login_failures.ACCOUNT_FAILURES + 1)]
    assert codes == [401] * login_failures.ACCOUNT_FAILURES + [429]
