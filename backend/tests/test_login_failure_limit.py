"""Signing in: guesses are limited however many requests arrive at once, and the clients behind the bundled
nginx each have their own request limit.

Behind nginx every request connects from the frontend container. The request limit for callers without
a login counted them all as that one address, so one client sending fast enough refused everyone's
sign-in. X-Forwarded-For is now read from a trusted proxy (TRUSTED_PROXIES) for that limit too.

Sign-in attempts are counted before the password is checked (auth/login_failures.py). An account guessed
from any number of clients is paced: past ACCOUNT_PACED_AFTER, an attempt before its "not before" time
gets 429, so its guesses stay about 225 a window. A client gets CLIENT_CHECKS checks running at once and
CLIENT_FAILURES attempts a window; one account from one client gets PAIR_FAILURES. None of a client's
limits stop another client. Sleeping in each request, as before, slowed each attempt but let any number
run at once. conftest's fresh_login_failures starts each test with nothing counted, in this process's
memory.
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


class Clock:
    """This process's clock for the counts, moved by hand."""

    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch) -> Clock:
    held = Clock()
    monkeypatch.setattr(login_failures, "_now", held)
    return held


@pytest.fixture
def checks(monkeypatch) -> list[str]:
    """Every password checked, recorded; a check is right for PASSWORD alone, with no bcrypt, so tests
    can send hundreds. (A name nobody has still gets 401: there's no user to sign in as.)"""
    from agenttel_server.auth.jwt import JWTManager

    checked: list[str] = []

    async def check(password: str, _hashed: str) -> bool:
        checked.append(password)
        return password == PASSWORD

    monkeypatch.setattr(JWTManager, "verify_password_in_thread", staticmethod(check))
    return checked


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


async def test_one_account_from_one_client_is_refused_past_its_limit(auth_on, checks):
    name, _ = await _user()
    async with _peer(PROXY) as http:
        for _ in range(login_failures.PAIR_FAILURES):
            assert (await _login(http, name, "wrong-guess", ATTACKER)).status_code == 401
        refused = await _login(http, name, PASSWORD, ATTACKER)
    assert refused.status_code == 429
    assert 0 < int(refused.headers["retry-after"]) <= login_failures.WINDOW_SECONDS
    assert "access_token" not in refused.text
    assert len(checks) == login_failures.PAIR_FAILURES  # refused before its password was checked


async def test_the_real_user_from_another_address_still_signs_in(auth_on, checks):
    name, _ = await _user()
    async with _peer(PROXY) as http:
        for _ in range(login_failures.PAIR_FAILURES + 5):
            await _login(http, name, "wrong-guess", ATTACKER)
        assert (await _login(http, name, PASSWORD, "192.0.2.200")).status_code == 200


async def test_one_client_failing_doesnt_stop_another_user_behind_the_same_address(auth_on, checks):
    """The demo's and the README's remote setups: every visitor can reach the backend from one address."""
    guessed, _ = await _user()
    other, _ = await _user()
    async with _peer(PROXY) as http:  # no X-Forwarded-For: everyone is the proxy's address
        for _ in range(login_failures.PAIR_FAILURES + 5):
            await _login(http, guessed, "wrong-guess")
        assert (await _login(http, guessed, PASSWORD)).status_code == 429  # only this pair is refused
        assert (await _login(http, other, PASSWORD)).status_code == 200


# --- one account from any clients: paced, by a time kept with the counts --------------------------


def _account(name_or_id: str) -> login_failures._Account:
    return login_failures._accounts[login_failures._account_key(name_or_id)]


async def test_an_account_guessed_from_many_clients_is_paced(auth_on, checks, clock):
    name, _ = await _user()
    user, _ = await auth_storage.get_user_signing_in(name)
    gaps: list[float] = []
    async with _peer(PROXY) as http:
        for n in range(login_failures.ACCOUNT_PACED_AFTER):
            assert (await _login(http, name, "wrong-guess", f"192.0.2.{n + 1}")).status_code == 401
        for n in range(5):
            assert (await _login(http, name, "wrong-guess", f"198.51.100.{n + 1}")).status_code == 401
            gap = _account(f"user:{user.id}").not_before - clock.now
            gaps.append(gap)
            too_soon = await _login(http, name, "wrong-guess", f"198.51.100.{n + 100}")
            assert too_soon.status_code == 429
            assert too_soon.headers["retry-after"] == str(max(1, int(-(-gap // 1))))
            assert "a few seconds" in too_soon.json()["detail"]
            clock.now += gap
        assert len(checks) == login_failures.ACCOUNT_PACED_AFTER + 5  # the ones too soon never checked
        # The real user, a few seconds later, signs in, and that forgets the account's counts
        clock.now += login_failures.PACE_MAX_SECONDS
        assert (await _login(http, name, PASSWORD, "203.0.113.9")).status_code == 200
    base = login_failures.PACE_BASE_SECONDS
    assert gaps == [base, base * 2, base * 4, login_failures.PACE_MAX_SECONDS, login_failures.PACE_MAX_SECONDS]
    assert login_failures._account_key(f"user:{user.id}") not in login_failures._accounts


def test_the_pace_grows_and_stops_at_a_few_seconds():
    paced_after = login_failures.ACCOUNT_PACED_AFTER
    gaps = [login_failures.pace_after(paced_after + n) for n in range(0, 8)]
    assert gaps[0] == 0
    assert gaps[1:4] == [0.5, 1.0, 2.0]
    assert max(gaps) == login_failures.PACE_MAX_SECONDS <= 5
    assert login_failures.pace_after(10_000) == login_failures.PACE_MAX_SECONDS
    # So an account's guesses a window stay about 225, whatever the number of addresses
    per_window = paced_after + login_failures.WINDOW_SECONDS / login_failures.PACE_MAX_SECONDS
    assert per_window < 250


async def test_a_thousand_addresses_at_once_get_the_paced_guesses_only(auth_on, checks, clock):
    """Sent at the same moment from 1,000 addresses, one account gets its guesses up to the pacing
    threshold and one more; every other attempt is refused before its password is checked."""
    name, _ = await _user()
    async with _peer(PROXY) as http:
        answers = await asyncio.gather(*[
            _login(http, name, "wrong-guess", f"10.{n // 250}.{n % 250}.1") for n in range(1000)
        ])
    codes = sorted(answer.status_code for answer in answers)
    allowed = login_failures.ACCOUNT_PACED_AFTER + 1
    assert codes == [401] * allowed + [429] * (1000 - allowed)
    assert len(checks) == allowed


# --- one client: a few checks at once, and so many a window, on any accounts ---------------------


async def test_a_burst_from_one_client_cant_starve_another_user(auth_on, monkeypatch):
    """One address sending 50 at once holds at most CLIENT_CHECKS of the password places; the rest get 429
    at once, and a user at another address signs in while that address's checks are still running."""
    from agenttel_server.auth import dependencies
    from agenttel_server.auth.jwt import JWTManager

    release = asyncio.Event()
    held: list[str] = []

    async def check(password: str, _hashed: str) -> bool:
        if password == "wrong-guess":
            held.append(password)
            await release.wait()
            return False
        return password == PASSWORD

    monkeypatch.setattr(JWTManager, "verify_password_in_thread", staticmethod(check))
    name, _ = await _user()
    async with _peer(PROXY) as http:
        burst = [asyncio.create_task(_login(http, f"nobody-{n}", "wrong-guess", ATTACKER)) for n in range(50)]
        while len(held) < login_failures.CLIENT_CHECKS or sum(task.done() for task in burst) < 50 - len(held):
            await asyncio.sleep(0.01)
        assert len(held) == login_failures.CLIENT_CHECKS
        assert dependencies._password_requests == login_failures.CLIENT_CHECKS
        busy = [task.result() for task in burst if task.done()]
        assert {answer.status_code for answer in busy} == {429}
        assert busy[0].headers["retry-after"] == "1"
        assert (await _login(http, name, PASSWORD, "192.0.2.201")).status_code == 200  # while they're held
        release.set()
        rest = await asyncio.gather(*[task for task in burst if not task.done()])
    assert {answer.status_code for answer in rest} == {401}
    assert login_failures._checks == {}  # every place given back


async def test_a_client_is_refused_past_its_attempts_on_any_accounts(auth_on, checks):
    name, _ = await _user()
    async with _peer(PROXY) as http:
        for n in range(login_failures.CLIENT_FAILURES):
            assert (await _login(http, f"nobody-{n}-{uuid.uuid4().hex[:6]}", "wrong-guess", ATTACKER)).status_code == 401
        refused = await _login(http, name, PASSWORD, ATTACKER)
        assert refused.status_code == 429
        assert "your address" in refused.json()["detail"]
        assert (await _login(http, name, PASSWORD, "192.0.2.202")).status_code == 200  # another client isn't


# --- what counts as one account --------------------------------------------------------------------


async def test_the_email_and_the_username_count_as_one_account(auth_on, checks):
    name, email = await _user()
    half = login_failures.PAIR_FAILURES // 2
    async with _peer(PROXY) as http:
        for _ in range(half):
            await _login(http, name, "wrong-guess", ATTACKER)
        for _ in range(login_failures.PAIR_FAILURES - half):
            await _login(http, email.upper(), "wrong-guess", ATTACKER)
        assert (await _login(http, name, PASSWORD, ATTACKER)).status_code == 429


async def test_signing_in_forgets_the_accounts_counts(auth_on, checks):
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


async def test_a_name_nobody_has_counts_as_it_would_match_if_someone_had_it(auth_on, checks):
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


async def test_a_burst_sent_at_once_gets_no_more_guesses(auth_on, checks):
    name, _ = await _user()
    async with _peer(PROXY) as http:
        answers = await asyncio.gather(*[_login(http, name, "wrong-guess", ATTACKER) for _ in range(50)])
    codes = [answer.status_code for answer in answers]
    assert set(codes) <= {401, 429}
    assert codes.count(401) == len(checks) <= login_failures.PAIR_FAILURES


# --- a new password forgets the account's counts --------------------------------------------------


async def _fail_to_the_limit(http: AsyncClient, name: str) -> None:
    for _ in range(login_failures.PAIR_FAILURES):
        await _login(http, name, "wrong-guess", ATTACKER)
    assert (await _login(http, name, "wrong-guess", ATTACKER)).status_code == 429


async def test_resetting_the_password_forgets_the_accounts_counts(auth_on, checks, capsys, monkeypatch):
    from agenttel_server import cli
    from agenttel_server.auth.jwt import JWTManager

    monkeypatch.setattr(settings, "redis_url", "")  # this process's counts, which the command can reach here
    name, _ = await _user()
    async with _peer(PROXY) as http:
        await _fail_to_the_limit(http, name)
        assert await cli.reset_password(name) == 0
        out = capsys.readouterr().out
        new = re.search(r"New password for \S+: (\S+)", out).group(1)
        # Without Redis the command can't reach the backend's counts, and says so
        assert "aren't forgotten yet" in out and "restarts" in out and "are forgotten." not in out
        monkeypatch.setattr(JWTManager, "verify_password_in_thread", staticmethod(lambda p, _h: _true(p == new)))
        assert (await _login(http, name, new, ATTACKER)).status_code == 200


async def _true(value: bool) -> bool:
    return value


async def test_reset_password_says_when_it_couldnt_forget_the_counts(auth_on, checks, capsys, monkeypatch):
    from agenttel_server import cli

    monkeypatch.setattr(settings, "redis_url", "redis://127.0.0.1:1/0")  # nothing answers there
    name, _ = await _user()
    assert await cli.reset_password(name) == 2
    captured = capsys.readouterr()
    assert "New password for" in captured.out  # the password is set all the same
    assert "are forgotten." not in captured.out
    assert "Couldn't forget" in captured.err


async def test_changing_the_password_forgets_the_accounts_counts(auth_on, checks):
    name, _ = await _user()
    async with _peer(PROXY) as http:
        token = (await _login(http, name, PASSWORD, "192.0.2.250")).json()["access_token"]
        await _fail_to_the_limit(http, name)
        changed = await http.post(
            "/api/auth/password", headers={"Authorization": f"Bearer {token}"},
            json={"current_password": PASSWORD, "new_password": PASSWORD + "-2"},
        )
        assert changed.status_code == 200
        assert (await _login(http, name, "wrong-guess", ATTACKER)).status_code == 401  # counting afresh


# --- shared between instances in Redis ------------------------------------------------------------


async def _clear_counts(client) -> None:
    """The test Redis's sign-in counts only: each test starts and ends with none, so no test reads another's."""
    keys = await client.keys(login_failures.KEY_PREFIX + "*")  # not scan_iter, which a test below takes away
    if keys:
        await client.delete(*keys)


@pytest.fixture
async def redis_clients():
    import redis.asyncio as aioredis

    clients = [aioredis.from_url(settings.redis_url, decode_responses=True) for _ in range(2)]
    await _clear_counts(clients[0])
    yield clients
    await _clear_counts(clients[0])
    for client in clients:
        await client.aclose()


async def test_two_instances_share_one_count_in_redis(auth_on, checks, monkeypatch, redis_clients):
    name, _ = await _user()
    instance_a, instance_b = redis_clients
    async with _peer(PROXY) as http:
        for n in range(login_failures.PAIR_FAILURES):
            monkeypatch.setattr(login_failures, "_redis", lambda c=(instance_a if n % 2 else instance_b): c)
            assert (await _login(http, name, "wrong-guess", ATTACKER)).status_code == 401
        login_failures.clear_memory()  # only Redis remembers them now
        assert (await _login(http, name, PASSWORD, ATTACKER)).status_code == 429


async def test_an_account_is_paced_in_redis_by_its_clock(auth_on, checks, monkeypatch, redis_clients):
    name, _ = await _user()
    monkeypatch.setattr(login_failures, "_redis", lambda: redis_clients[0])
    async with _peer(PROXY) as http:
        answers = await asyncio.gather(*[
            _login(http, name, "wrong-guess", f"10.9.{n // 250}.{n % 250}") for n in range(200)
        ])
        allowed = login_failures.ACCOUNT_PACED_AFTER + 1
        assert sorted(answer.status_code for answer in answers) == [401] * allowed + [429] * (200 - allowed)
        assert len(checks) == allowed
        await asyncio.sleep(login_failures.PACE_BASE_SECONDS + 0.1)
        assert (await _login(http, name, PASSWORD, "203.0.113.10")).status_code == 200  # the person, a moment later


async def test_a_burst_gets_no_more_guesses_in_redis_either(auth_on, checks, monkeypatch, redis_clients):
    name, _ = await _user()
    monkeypatch.setattr(login_failures, "_redis", lambda: redis_clients[0])
    async with _peer(PROXY) as http:
        answers = await asyncio.gather(*[_login(http, name, "wrong-guess", ATTACKER) for _ in range(50)])
    assert [a.status_code for a in answers].count(401) == len(checks) <= login_failures.PAIR_FAILURES


async def test_taking_attempts_back_in_redis_is_one_step(auth_on, monkeypatch, redis_clients):
    """Taken back at the same moment, a count ends at nothing, never below it or left behind."""
    redis = redis_clients[0]
    monkeypatch.setattr(login_failures, "_redis", lambda: redis)
    # 198.18.0.0/15, which no other test sends from, and a new one each run
    n = uuid.uuid4().int % 65_536
    address = f"198.18.{n // 256}.{n % 256}"
    attempts = [await login_failures.reserve(None, f"nobody-{uuid.uuid4().hex}", address) for _ in range(3)]
    await asyncio.gather(*[login_failures.not_checked(attempt) for attempt in attempts for _ in range(3)])
    assert await redis.get(attempts[0].client) is None
    for attempt in attempts:
        assert await redis.exists(attempt.account) == 0


async def test_forgetting_an_account_in_redis_is_one_delete(auth_on, checks, monkeypatch, redis_clients):
    redis = redis_clients[0]
    monkeypatch.setattr(login_failures, "_redis", lambda: redis)
    name, _ = await _user()
    user, _ = await auth_storage.get_user_signing_in(name)
    async with _peer(PROXY) as http:
        for n in range(5):
            await _login(http, name, "wrong-guess", f"192.0.2.{n + 10}")
    key = login_failures._account_key(f"user:{user.id}")
    assert await redis.hget(key, "n") == "5"  # one hash holds the account's count and its clients

    async def no_scans(*_a, **_k):
        raise AssertionError("forgetting an account read through Redis")

    monkeypatch.setattr(redis, "scan_iter", no_scans)
    assert await login_failures.forget_account(user.id) == "done"
    assert await redis.exists(key) == 0


async def test_reset_password_forgets_the_counts_in_redis(auth_on, checks, monkeypatch, redis_clients, capsys):
    from agenttel_server import cli
    from agenttel_server.auth.jwt import JWTManager

    name, _ = await _user()
    monkeypatch.setattr(login_failures, "_redis", lambda: redis_clients[0])
    async with _peer(PROXY) as http:
        await _fail_to_the_limit(http, name)
        assert await cli.reset_password(name) == 0
        out = capsys.readouterr().out
        assert "are forgotten." in out
        new = re.search(r"New password for \S+: (\S+)", out).group(1)
        login_failures.clear_memory()
        monkeypatch.setattr(JWTManager, "verify_password_in_thread", staticmethod(lambda p, _h: _true(p == new)))
        assert (await _login(http, name, new, ATTACKER)).status_code == 200


class _BrokenRedis:
    def __getattr__(self, name):
        raise ConnectionError("gone")


async def test_without_an_answer_from_redis_this_process_counts(auth_on, checks, monkeypatch):
    name, _ = await _user()
    monkeypatch.setattr(login_failures, "_redis", lambda: _BrokenRedis())
    async with _peer(PROXY) as http:
        codes = [(await _login(http, name, "wrong-guess", ATTACKER)).status_code
                 for _ in range(login_failures.PAIR_FAILURES + 1)]
    assert codes == [401] * login_failures.PAIR_FAILURES + [429]
    assert login_failures._accounts  # counted here
