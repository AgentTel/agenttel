"""Signing in: guesses are throttled, never locked, and the clients behind the bundled nginx each have their
own request limit.

Behind nginx every request connects from the frontend container. The request limit for callers without
a login counted them all as that one address, so one client sending fast enough refused everyone's
sign-in. X-Forwarded-For is now read from a trusted proxy (TRUSTED_PROXIES) for that limit too.

Sign-in attempts are counted before the password is checked (auth/login_failures.py). Only one account
from one client is refused, past PAIR_FAILURES; an account guessed from many clients, or a client guessing
many accounts, is slowed, and a right password still signs in. conftest's fresh_login_failures starts
each test with nothing counted, in this process's memory.
"""

from __future__ import annotations

import asyncio
import re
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
ATTACKER = "192.0.2.66"
PASSWORD = "the-right-password-1"


@pytest.fixture
async def auth_on(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "trusted_proxies", PROXY, raising=False)
    await auth_storage.initialize(storage.db)


@pytest.fixture
def waits(monkeypatch) -> list[float]:
    """The waits slowed sign-ins are given, recorded instead of slept."""
    from agenttel_server.api import auth as auth_api

    seen: list[float] = []

    async def wait(seconds: float) -> None:
        seen.append(seconds)

    monkeypatch.setattr(auth_api, "_wait", wait)
    return seen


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


# --- one account from one client: refused past its limit ---------------------------------------


async def test_one_account_from_one_client_is_refused_past_its_limit(auth_on):
    name, _ = await _user()
    async with _peer(PROXY) as http:
        for _ in range(login_failures.PAIR_FAILURES):
            assert (await _login(http, name, "wrong-guess", ATTACKER)).status_code == 401
        refused = await _login(http, name, PASSWORD, ATTACKER)
    assert refused.status_code == 429
    assert 0 < int(refused.headers["retry-after"]) <= login_failures.WINDOW_SECONDS
    assert "access_token" not in refused.text


async def test_the_real_user_from_another_address_still_signs_in(auth_on, waits):
    name, _ = await _user()
    async with _peer(PROXY) as http:
        for _ in range(login_failures.PAIR_FAILURES + 5):
            await _login(http, name, "wrong-guess", ATTACKER)
        assert (await _login(http, name, PASSWORD, "192.0.2.200")).status_code == 200


async def test_one_client_failing_doesnt_stop_another_user_behind_the_same_address(auth_on, waits):
    """The demo's and the README's remote setups: every visitor can reach the backend from one address."""
    guessed, _ = await _user()
    other, _ = await _user()
    async with _peer(PROXY) as http:  # no X-Forwarded-For: everyone is the proxy's address
        for _ in range(login_failures.CLIENT_SLOW_AFTER + 5):
            await _login(http, guessed, "wrong-guess")
        for n in range(login_failures.CLIENT_SLOW_AFTER):
            await _login(http, f"nobody-{n}-{uuid.uuid4().hex[:6]}", "wrong-guess")
        assert (await _login(http, guessed, PASSWORD)).status_code == 429  # only this pair is refused
        assert (await _login(http, other, PASSWORD)).status_code == 200


# --- one account from any client, and one client on any account: slowed, never refused -----------


async def test_an_account_guessed_from_many_clients_is_slowed_and_its_user_still_signs_in(auth_on, waits):
    name, _ = await _user()
    async with _peer(PROXY) as http:
        for n in range(login_failures.ACCOUNT_SLOW_AFTER):
            assert (await _login(http, name, "wrong-guess", f"192.0.2.{n + 1}")).status_code == 401
        assert waits == []
        for n in range(4):
            assert (await _login(http, name, "wrong-guess", f"198.51.100.{n + 1}")).status_code == 401
        answer = await _login(http, name, PASSWORD, "203.0.113.9")
    assert answer.status_code == 200
    base = login_failures.DELAY_BASE_SECONDS
    assert waits == [base, base * 2, base * 4, login_failures.MAX_DELAY_SECONDS, login_failures.MAX_DELAY_SECONDS]


async def test_a_client_guessing_many_accounts_is_slowed_and_still_signs_in(auth_on, waits):
    name, _ = await _user()
    async with _peer(PROXY) as http:
        for n in range(login_failures.CLIENT_SLOW_AFTER):
            await _login(http, f"nobody-{n}-{uuid.uuid4().hex[:6]}", "wrong-guess", "192.0.2.77")
        assert waits == []
        assert (await _login(http, name, PASSWORD, "192.0.2.77")).status_code == 200
    assert waits == [login_failures.DELAY_BASE_SECONDS]


def test_the_wait_grows_and_stops_at_a_few_seconds():
    slow_after = login_failures.ACCOUNT_SLOW_AFTER
    waits = [login_failures.delay_for(slow_after + n, slow_after) for n in range(-1, 8)]
    assert waits[0] == 0
    assert waits[1:4] == [0.5, 1.0, 2.0]
    assert max(waits) == login_failures.MAX_DELAY_SECONDS <= 5
    assert login_failures.delay_for(10_000, slow_after) == login_failures.MAX_DELAY_SECONDS


async def test_a_slowed_attempt_waits_before_it_takes_a_password_place(auth_on, monkeypatch):
    """Waiting attempts don't hold the places the password checks of everyone else need."""
    from agenttel_server.api import auth as auth_api
    from agenttel_server.auth import dependencies

    seen: list[int] = []

    async def wait(seconds: float) -> None:
        seen.append(dependencies._password_requests)

    monkeypatch.setattr(auth_api, "_wait", wait)
    name, _ = await _user()
    async with _peer(PROXY) as http:
        for n in range(login_failures.ACCOUNT_SLOW_AFTER + 1):
            await _login(http, name, "wrong-guess", f"192.0.2.{n + 1}")
    assert seen == [0]


# --- what counts as one account --------------------------------------------------------------------


async def test_the_email_and_the_username_count_as_one_account(auth_on):
    name, email = await _user()
    half = login_failures.PAIR_FAILURES // 2
    async with _peer(PROXY) as http:
        for _ in range(half):
            await _login(http, name, "wrong-guess", ATTACKER)
        for _ in range(login_failures.PAIR_FAILURES - half):
            await _login(http, email.upper(), "wrong-guess", ATTACKER)
        assert (await _login(http, name, PASSWORD, ATTACKER)).status_code == 429


async def test_signing_in_forgets_the_accounts_counts(auth_on):
    name, _ = await _user()
    async with _peer(PROXY) as http:
        for _ in range(login_failures.PAIR_FAILURES - 1):
            await _login(http, name, "wrong-guess", ATTACKER)
        assert (await _login(http, name, PASSWORD, ATTACKER)).status_code == 200
        for _ in range(login_failures.PAIR_FAILURES):
            assert (await _login(http, name, "wrong-guess", ATTACKER)).status_code == 401
        assert (await _login(http, name, PASSWORD, ATTACKER)).status_code == 429


async def _refused_after_limit(http: AsyncClient, typed: str, then: str) -> int:
    for _ in range(login_failures.PAIR_FAILURES):
        await _login(http, typed, "wrong-guess", ATTACKER)
    return (await _login(http, then, "wrong-guess", ATTACKER)).status_code


async def test_a_name_nobody_has_counts_as_it_would_match_if_someone_had_it(auth_on):
    """A username matches as typed, an email whatever its capitals: a name nobody has is counted the same
    way, so whether a 429 comes doesn't tell who has an account."""
    name, email = await _user()
    nobody = f"nobody{uuid.uuid4().hex[:8]}"
    nobody_email = f"{nobody}@example.com"
    async with _peer(PROXY) as http:
        # Another capital is another username, for a user and for nobody alike
        assert await _refused_after_limit(http, name, name.upper()) == 401
        assert await _refused_after_limit(http, nobody, nobody.upper()) == 401
        # An email's capitals and spaces don't matter, for a user's email and for nobody's alike
        assert await _refused_after_limit(http, email, f" {email.upper()} ") == 429
        assert await _refused_after_limit(http, nobody_email, f" {nobody_email.upper()} ") == 429


# --- a burst gets no more guesses -----------------------------------------------------------------


async def _burst(http: AsyncClient, name: str, size: int = 50) -> list[int]:
    answers = await asyncio.gather(*[_login(http, name, "wrong-guess", ATTACKER) for _ in range(size)])
    return sorted(answer.status_code for answer in answers)


async def test_a_burst_sent_at_once_gets_no_more_guesses(auth_on, monkeypatch):
    name, _ = await _user()
    checked = _count_password_checks(monkeypatch)
    async with _peer(PROXY) as http:
        codes = await _burst(http, name)
    assert codes == [401] * login_failures.PAIR_FAILURES + [429] * (50 - login_failures.PAIR_FAILURES)
    assert len(checked) == login_failures.PAIR_FAILURES


def _count_password_checks(monkeypatch) -> list[str]:
    from agenttel_server.auth.jwt import JWTManager

    checked: list[str] = []
    real = JWTManager.verify_password_in_thread

    async def counting(password: str, hashed: str) -> bool:
        checked.append(password)
        return await real(password, hashed)

    monkeypatch.setattr(JWTManager, "verify_password_in_thread", staticmethod(counting))
    return checked


# --- a new password forgets the account's counts --------------------------------------------------


async def test_resetting_the_password_forgets_the_accounts_counts(auth_on, capsys):
    from agenttel_server import cli

    name, _ = await _user()
    async with _peer(PROXY) as http:
        for _ in range(login_failures.PAIR_FAILURES):
            await _login(http, name, "wrong-guess", ATTACKER)
        assert await cli.reset_password(name) == 0
        new = re.search(r"New password for \S+: (\S+)", capsys.readouterr().out).group(1)
        assert (await _login(http, name, new, ATTACKER)).status_code == 200


async def test_changing_the_password_forgets_the_accounts_counts(auth_on):
    name, _ = await _user()
    async with _peer(PROXY) as http:
        token = (await _login(http, name, PASSWORD, "192.0.2.250")).json()["access_token"]
        for _ in range(login_failures.PAIR_FAILURES):
            await _login(http, name, "wrong-guess", ATTACKER)
        changed = await http.post(
            "/api/auth/password", headers={"Authorization": f"Bearer {token}"},
            json={"current_password": PASSWORD, "new_password": "the-new-password-2"},
        )
        assert changed.status_code == 200
        assert (await _login(http, name, "the-new-password-2", ATTACKER)).status_code == 200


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
        for n in range(login_failures.PAIR_FAILURES):
            monkeypatch.setattr(login_failures, "_redis", lambda c=(instance_a if n % 2 else instance_b): c)
            assert (await _login(http, name, "wrong-guess", ATTACKER)).status_code == 401
        login_failures._memory.clear()  # only Redis remembers them now
        assert (await _login(http, name, PASSWORD, ATTACKER)).status_code == 429


async def test_a_burst_gets_no_more_guesses_in_redis_either(auth_on, monkeypatch, redis_clients):
    name, _ = await _user()
    monkeypatch.setattr(login_failures, "_redis", lambda: redis_clients[0])
    checked = _count_password_checks(monkeypatch)
    async with _peer(PROXY) as http:
        codes = await _burst(http, name)
    assert codes.count(401) == login_failures.PAIR_FAILURES
    assert len(checked) == login_failures.PAIR_FAILURES


async def test_reset_password_forgets_the_counts_in_redis(auth_on, monkeypatch, redis_clients, capsys):
    from agenttel_server import cli

    name, _ = await _user()
    monkeypatch.setattr(login_failures, "_redis", lambda: redis_clients[0])
    async with _peer(PROXY) as http:
        for _ in range(login_failures.PAIR_FAILURES):
            await _login(http, name, "wrong-guess", ATTACKER)
        assert await cli.reset_password(name) == 0
        new = re.search(r"New password for \S+: (\S+)", capsys.readouterr().out).group(1)
        login_failures._memory.clear()
        assert (await _login(http, name, new, ATTACKER)).status_code == 200


class _BrokenRedis:
    def __getattr__(self, name):
        raise ConnectionError("gone")


async def test_without_an_answer_from_redis_this_process_counts(auth_on, monkeypatch):
    name, _ = await _user()
    monkeypatch.setattr(login_failures, "_redis", lambda: _BrokenRedis())
    async with _peer(PROXY) as http:
        codes = [(await _login(http, name, "wrong-guess", ATTACKER)).status_code
                 for _ in range(login_failures.PAIR_FAILURES + 1)]
    assert codes == [401] * login_failures.PAIR_FAILURES + [429]
