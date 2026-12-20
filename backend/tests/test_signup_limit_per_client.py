"""Each client has its own sign-up limit, and can't choose the address it's counted under.

Behind the bundled nginx every sign-up connects from the frontend container, so they all shared one
count of 5 an hour. X-Forwarded-For is believed only from a trusted proxy (TRUSTED_PROXIES), read from
the right: the first entry that isn't a trusted proxy is the client, and what the client wrote to the
left of it is never read.

The peer each request connects from is set with ASGITransport(client=...); each test has its own
addresses, and conftest's fresh_signup_count starts each with nothing counted, in this process.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid

import pytest
from httpx import ASGITransport, AsyncClient

from agenttel_server.api import auth as auth_api
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.main import app

PROXY = "172.30.0.5"
NEXT_TO_THE_PROXY = "172.30.0.6"
LIMIT = 5
ADDRESS_LOGGER = "agenttel_server.middleware.client_address"


@pytest.fixture
async def signup_on(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "signup_enabled", True)
    monkeypatch.setattr(settings, "trusted_proxies", PROXY, raising=False)
    await auth_storage.initialize(storage.db)


def _peer(address: str) -> AsyncClient:
    """An HTTP client whose requests connect from ``address``."""
    return AsyncClient(transport=ASGITransport(app=app, client=(address, 40000)), base_url="http://test")


async def _signup(http: AsyncClient, forwarded: str | list[str] | None = None) -> int:
    """One sign-up attempt, with X-Forwarded-For as one line or several. Every attempt has its own
    email and team, so only the limit refuses one."""
    headers = [("x-forwarded-for", line) for line in ([forwarded] if isinstance(forwarded, str) else forwarded or [])]
    answer = await http.post("/api/auth/signup", headers=headers, json={
        "name": "Jane Smith", "email": f"jane.{uuid.uuid4().hex[:10]}@example.com",
        "password": "a-long-enough-password", "company_name": f"Payments {uuid.uuid4().hex[:10]}",
    })
    assert answer.status_code in (201, 429), answer.text
    return answer.status_code


def _five_then_429(codes: list[int]) -> bool:
    return codes == [201] * LIMIT + [429]


# --- through the trusted proxy ------------------------------------------------------------------


async def test_two_clients_behind_the_proxy_each_get_their_own_five(signup_on):
    async with _peer(PROXY) as http:
        first, second = [], []
        for _ in range(LIMIT + 1):
            first.append(await _signup(http, "192.0.2.20"))
            second.append(await _signup(http, "192.0.2.21"))

    assert _five_then_429(first) and _five_then_429(second)


async def test_two_proxies_both_trusted_count_the_client_before_them(signup_on, monkeypatch):
    monkeypatch.setattr(settings, "trusted_proxies", f"{PROXY}, {NEXT_TO_THE_PROXY}", raising=False)
    async with _peer(NEXT_TO_THE_PROXY) as http:
        codes = [await _signup(http, f"198.51.100.{i}, 192.0.2.50, {PROXY}") for i in range(LIMIT + 1)]
        other = await _signup(http, f"192.0.2.51, {PROXY}")

    assert _five_then_429(codes) and other == 201


async def test_an_ipv6_client_is_counted_by_its_64_and_a_mapped_ipv4_one_by_its_address(signup_on):
    async with _peer(PROXY) as http:
        v6 = [await _signup(http, f"2001:db8:1:2::{i + 1:x}") for i in range(LIMIT)]
        v6.append(await _signup(http, "2001:db8:1:2:abcd::1"))  # the same /64
        mapped = [await _signup(http, "::ffff:192.0.2.60") for _ in range(3)]
        mapped += [await _signup(http, "192.0.2.60") for _ in range(3)]

    assert _five_then_429(v6) and _five_then_429(mapped)


# --- what a client can't choose -----------------------------------------------------------------

SPOOFS = {
    # peer, and the X-Forwarded-For of attempt i (one line, or several)
    "a direct client naming another address each time": ("203.0.113.7", lambda i: f"198.51.100.{i}"),
    "a direct client sending two header lines": ("203.0.113.8", lambda i: [f"198.51.100.{i}", f"198.51.100.{i + 50}"]),
    "a client behind the proxy writing its own entries first": (PROXY, lambda i: f"198.51.100.{i}, 192.0.2.10"),
    "a peer on the proxy's network that isn't the proxy": (NEXT_TO_THE_PROXY, lambda i: f"198.51.100.{i}"),
    "a client writing the proxy's own address": (PROXY, lambda i: f"198.51.100.{i}, {PROXY}, 192.0.2.11"),
    "a client writing junk": (PROXY, lambda i: f"junk-{i}, 198.51.100.{i}, not an address, 192.0.2.12"),
    "a client sending a second header line": (PROXY, lambda i: [f"198.51.100.{i}", f"198.51.100.{i + 50}, 192.0.2.13"]),
}


@pytest.mark.parametrize("case", list(SPOOFS))
async def test_a_client_cant_choose_the_address_it_is_counted_under(signup_on, case):
    peer, forwarded = SPOOFS[case]
    async with _peer(peer) as http:
        codes = [await _signup(http, forwarded(i)) for i in range(LIMIT + 1)]

    assert _five_then_429(codes)


async def test_an_entry_that_isnt_an_address_ends_the_walk_at_the_last_address_reached(signup_on, monkeypatch):
    """Two trusted proxies, and junk between the client's entries and the first proxy: the walk stops at the
    junk and counts the proxy it reached, never an entry to the junk's left."""
    monkeypatch.setattr(settings, "trusted_proxies", f"{PROXY}, {NEXT_TO_THE_PROXY}", raising=False)
    async with _peer(NEXT_TO_THE_PROXY) as http:
        codes = [await _signup(http, f"198.51.100.{i}, unknown, {PROXY}") for i in range(LIMIT + 1)]

    assert _five_then_429(codes)


async def test_trusting_everyone_or_a_typo_trusts_nobody_with_one_warning(signup_on, monkeypatch, caplog):
    monkeypatch.setattr(settings, "trusted_proxies", "*, 0.0.0.0/0, ::/0, 172.30.0.300", raising=False)
    with caplog.at_level(logging.WARNING, logger=ADDRESS_LOGGER):
        async with _peer(PROXY) as http:
            codes = [await _signup(http, f"198.51.100.{i}") for i in range(LIMIT + 1)]

    assert _five_then_429(codes)
    warnings = [r.getMessage() for r in caplog.records if r.name == ADDRESS_LOGGER]
    assert len(warnings) == 1
    assert all(entry in warnings[0] for entry in ("'*'", "'0.0.0.0/0'", "'::/0'", "'172.30.0.300'"))


async def test_a_proxy_named_localhost_is_trusted_at_its_address(signup_on, monkeypatch):
    monkeypatch.setattr(settings, "trusted_proxies", "localhost", raising=False)
    async with _peer("127.0.0.1") as http:
        codes = [await _signup(http, f"198.51.100.{i}") for i in range(LIMIT + 1)]

    assert codes == [201] * (LIMIT + 1)


# --- counted in Redis -----------------------------------------------------------------------------


@pytest.fixture
async def redis_clients():
    """Clients of the test session's Redis of their own, as two app instances would have."""
    import redis.asyncio as aioredis

    clients = [aioredis.from_url(settings.redis_url, decode_responses=True) for _ in range(2)]
    yield clients
    async for key in clients[0].scan_iter(match="agenttel:signup:*"):
        await clients[0].delete(key)
    for client in clients:
        await client.aclose()


async def test_two_instances_share_one_count_in_redis(signup_on, monkeypatch, redis_clients):
    instance_a, instance_b = redis_clients
    async with _peer(PROXY) as http:
        monkeypatch.setattr(auth_api, "_signup_redis", lambda: instance_a, raising=False)
        codes = [await _signup(http, "192.0.2.80") for _ in range(3)]
        auth_api._signup_attempts.clear()  # the other instance's memory has none of them
        monkeypatch.setattr(auth_api, "_signup_redis", lambda: instance_b, raising=False)
        codes += [await _signup(http, "192.0.2.80") for _ in range(3)]

    assert _five_then_429(codes)
    assert auth_api._signup_attempts == {}  # Redis counted them all


async def test_six_sign_ups_at_once_let_five_through(signup_on, monkeypatch, redis_clients):
    monkeypatch.setattr(auth_api, "_signup_redis", lambda: redis_clients[0], raising=False)
    async with _peer(PROXY) as http:
        codes = await asyncio.gather(*(_signup(http, "192.0.2.81") for _ in range(LIMIT + 1)))
        late = await _signup(http, "192.0.2.81")

    assert sorted(codes) == [201] * LIMIT + [429]
    assert late == 429  # a refused attempt isn't counted, and the five still are
    assert await redis_clients[0].zcard("agenttel:signup:192.0.2.81") == LIMIT  # counted in Redis, where every instance reads


class _ZremFails:
    """A Redis client whose ZREM fails or takes too long, all else as the real one."""

    def __init__(self, real, how: str) -> None:
        self.real, self.how = real, how

    def __getattr__(self, name: str):
        return getattr(self.real, name)

    async def zrem(self, *args):
        if self.how == "fails":
            from redis.exceptions import ConnectionError as RedisConnectionError

            raise RedisConnectionError("gone")
        await asyncio.sleep(1.5)
        return await self.real.zrem(*args)


@pytest.mark.parametrize("how", ["fails", "slow"])
async def test_a_refusal_in_redis_stands_when_the_attempt_cant_be_taken_out(signup_on, monkeypatch, redis_clients, how):
    counted = _ZremFails(redis_clients[0], how)
    monkeypatch.setattr(auth_api, "_signup_redis", lambda: counted, raising=False)
    async with _peer(PROXY) as http:
        codes = [await _signup(http, "192.0.2.84") for _ in range(LIMIT + 1)]

    assert _five_then_429(codes)


async def test_a_redis_that_refuses_still_leaves_a_limit_of_five(signup_on, monkeypatch):
    import redis.asyncio as aioredis

    refusing = aioredis.from_url("redis://127.0.0.1:1", socket_connect_timeout=0.5)
    monkeypatch.setattr(auth_api, "_signup_redis", lambda: refusing, raising=False)
    try:
        async with _peer(PROXY) as http:
            codes = [await _signup(http, "192.0.2.82") for _ in range(LIMIT + 1)]
    finally:
        await refusing.aclose()

    assert _five_then_429(codes)


async def test_a_redis_that_never_answers_leaves_a_limit_of_five_and_a_second_each(signup_on, monkeypatch):
    import redis.asyncio as aioredis

    async def silent(reader, writer):
        await reader.read()  # takes the commands, answers none

    server = await asyncio.start_server(silent, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    mute = aioredis.from_url(f"redis://127.0.0.1:{port}", socket_connect_timeout=5, socket_timeout=30)
    monkeypatch.setattr(auth_api, "_signup_redis", lambda: mute, raising=False)
    try:
        async with _peer(PROXY) as http:
            took, codes = [], []
            for _ in range(LIMIT + 1):
                started = time.monotonic()
                codes.append(await _signup(http, "192.0.2.83"))
                took.append(time.monotonic() - started)
    finally:
        await mute.aclose()
        server.close()

    assert _five_then_429(codes)
    assert max(took) < 2.5
