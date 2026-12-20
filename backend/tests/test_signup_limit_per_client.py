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
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient

from agenttel_server.api import auth as auth_api
from agenttel_server.auth.jwt import JWTManager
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


@pytest.fixture
def redis_gets_long_to_answer(monkeypatch):
    """Redis's one second is also how long a busy machine may take to read its answer. A test of what Redis
    counts gives it far longer, so it can't turn into a test of what happens without Redis."""
    monkeypatch.setattr(auth_api, "_SIGNUP_REDIS_WAIT_SECONDS", 20.0)


async def test_two_instances_share_one_count_in_redis(signup_on, monkeypatch, redis_clients, redis_gets_long_to_answer):
    instance_a, instance_b = redis_clients
    async with _peer(PROXY) as http:
        monkeypatch.setattr(auth_api, "_signup_redis", lambda: instance_a, raising=False)
        codes = [await _signup(http, "192.0.2.80") for _ in range(3)]
        auth_api._signup_attempts.clear()  # the other instance's memory has none of them
        monkeypatch.setattr(auth_api, "_signup_redis", lambda: instance_b, raising=False)
        codes += [await _signup(http, "192.0.2.80") for _ in range(3)]

    assert _five_then_429(codes)
    assert await instance_a.zcard("agenttel:signup:192.0.2.80") == LIMIT  # Redis counted them all
    assert len(auth_api._signup_attempts["192.0.2.80"]) == 2  # this instance's own: too few to refuse by


async def test_six_sign_ups_at_once_let_five_through(signup_on, monkeypatch, redis_clients, redis_gets_long_to_answer):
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


# --- Redis counts some attempts and not others ----------------------------------------------------


class _Unsteady:
    """The real Redis client, whose reply to each count is the next in ``replies``, then "counted".

    "lost" runs the count and gives no answer, as when the second to wait has run out. "failed" doesn't run
    it. Both fail at once, so nothing here depends on how fast the machine is. ``hold`` makes each count
    wait until that many are under way.
    """

    def __init__(self, real, replies: list[str], hold: int = 1) -> None:
        self.real, self.replies, self.hold = real, list(replies), hold
        self.all_here = asyncio.Event()

    def __getattr__(self, name: str):
        return getattr(self.real, name)

    def pipeline(self, **options):
        pipe = self.real.pipeline(**options)
        reply = self.replies.pop(0) if self.replies else "counted"
        run = pipe.execute

        async def execute():
            self.hold -= 1
            if self.hold <= 0:
                self.all_here.set()
            await self.all_here.wait()
            if reply == "failed":
                raise ConnectionError("gone")
            answer = await run()
            if reply == "lost":
                raise TimeoutError  # its text is empty
            return answer

        pipe.execute = execute
        return pipe


COUNTED, LOST, FAILED = "counted", "lost", "failed"


@pytest.mark.parametrize("replies", [
    [COUNTED] * 5 + [LOST],
    [COUNTED] * 5 + [FAILED],
    [LOST, COUNTED, LOST, COUNTED, LOST, COUNTED],
    [FAILED, COUNTED, FAILED, COUNTED, COUNTED, FAILED],
    [LOST] * 6,
    [LOST] + [COUNTED] * 5,
    [FAILED] + [COUNTED] * 5,
    [FAILED] * 4 + [COUNTED] * 2,
], ids=", ".join)
async def test_five_get_through_whichever_attempts_redis_counts(
    signup_on, monkeypatch, redis_clients, redis_gets_long_to_answer, replies,
):
    """What this process let through counts when Redis doesn't answer, and in Redis once it does. An attempt
    Redis counted without saying so counts once: the fifth still gets through. The sixth is refused, and isn't
    left counted."""
    unsteady = _Unsteady(redis_clients[0], replies)
    monkeypatch.setattr(auth_api, "_signup_redis", lambda: unsteady)
    async with _peer(PROXY) as http:
        codes = [await _signup(http, "192.0.2.85") for _ in replies]

    assert _five_then_429(codes)
    in_redis = await redis_clients[0].zcard("agenttel:signup:192.0.2.85")
    last_it_ran = max(i for i, reply in enumerate(replies) if reply != FAILED)  # it was told of all before this one too
    assert in_redis == min(last_it_ran + 1, LIMIT)


async def test_five_of_six_at_once_get_through_when_redis_fails_for_one(
    signup_on, monkeypatch, redis_clients, redis_gets_long_to_answer,
):
    """The one it fails for is refused: the other five are still asking Redis, and may all get through."""
    unsteady = _Unsteady(redis_clients[0], [FAILED], hold=LIMIT + 1)
    monkeypatch.setattr(auth_api, "_signup_redis", lambda: unsteady)
    async with _peer(PROXY) as http:
        codes = await asyncio.gather(*(_signup(http, "192.0.2.86") for _ in range(LIMIT + 1)))

    assert sorted(codes) == [201] * LIMIT + [429]


async def test_redis_counts_what_got_through_while_it_didnt_answer(
    signup_on, monkeypatch, redis_clients, redis_gets_long_to_answer,
):
    """This process let four through without Redis. Once Redis answers, every instance's count has them."""
    unsteady = _Unsteady(redis_clients[0], [FAILED] * (LIMIT - 1))
    monkeypatch.setattr(auth_api, "_signup_redis", lambda: unsteady)
    async with _peer(PROXY) as http:
        codes = [await _signup(http, "192.0.2.87") for _ in range(LIMIT)]
        auth_api._signup_attempts.clear()  # another instance, whose memory has none of them
        codes.append(await _signup(http, "192.0.2.87"))

    assert _five_then_429(codes)


async def test_redis_decides_once_it_answers(signup_on, monkeypatch, redis_clients, redis_gets_long_to_answer):
    """Another instance let five through in Redis. This one, which lets five more through while Redis is away,
    refuses the next once it's back, and leaves Redis the ten that got through."""
    others = {f"{time.time():.6f}:other{i}": time.time() for i in range(LIMIT)}
    await redis_clients[0].zadd("agenttel:signup:192.0.2.91", others)
    unsteady = _Unsteady(redis_clients[0], [FAILED] * LIMIT)
    monkeypatch.setattr(auth_api, "_signup_redis", lambda: unsteady)
    async with _peer(PROXY) as http:
        codes = [await _signup(http, "192.0.2.91") for _ in range(LIMIT + 1)]

    assert _five_then_429(codes)
    assert await redis_clients[0].zcard("agenttel:signup:192.0.2.91") == LIMIT * 2


async def test_redis_isnt_told_of_an_attempt_still_being_decided(
    signup_on, monkeypatch, redis_clients, redis_gets_long_to_answer,
):
    """Two at once: each tells Redis of itself alone, so one that ends up refused can't count against the other."""
    told: list[int] = []
    count = auth_api._signups_in_redis

    async def counting(client, key, members):
        told.append(len(members))
        return await count(client, key, members)

    monkeypatch.setattr(auth_api, "_signups_in_redis", counting)
    unsteady = _Unsteady(redis_clients[0], [], hold=2)
    monkeypatch.setattr(auth_api, "_signup_redis", lambda: unsteady)
    async with _peer(PROXY) as http:
        codes = await asyncio.gather(*(_signup(http, "192.0.2.92") for _ in range(2)))
        codes.append(await _signup(http, "192.0.2.92"))

    assert codes == [201] * 3 and told == [1, 1, 3]


async def test_an_hour_that_ends_while_redis_is_asked_is_over(signup_on, monkeypatch):
    """Five got through without Redis. Redis doesn't answer about the next either, and by then they're an hour old."""
    start, ahead = time.monotonic(), [0.0] * LIMIT + [3601.0]

    def gone(**_):
        monkeypatch.setattr(auth_api, "time", SimpleNamespace(time=time.time, monotonic=lambda passed=ahead.pop(0): start + passed))
        raise ConnectionError("gone")

    monkeypatch.setattr(auth_api, "_signup_redis", lambda: SimpleNamespace(pipeline=gone))
    async with _peer(PROXY) as http:
        codes = [await _signup(http, "192.0.2.93") for _ in range(LIMIT + 1)]

    assert codes == [201] * (LIMIT + 1)


async def test_redis_isnt_told_of_a_sign_up_over_an_hour_old(signup_on, monkeypatch, redis_clients, redis_gets_long_to_answer):
    """Five got through without Redis over an hour ago: the next starts a new count in Redis."""
    unsteady = _Unsteady(redis_clients[0], [FAILED] * LIMIT)
    monkeypatch.setattr(auth_api, "_signup_redis", lambda: unsteady)
    async with _peer(PROXY) as http:
        codes = [await _signup(http, "192.0.2.94") for _ in range(LIMIT)]
        later = SimpleNamespace(time=lambda: time.time() + 3601, monotonic=lambda: time.monotonic() + 3601)
        monkeypatch.setattr(auth_api, "time", later)
        codes.append(await _signup(http, "192.0.2.94"))

    assert codes == [201] * (LIMIT + 1)
    assert await redis_clients[0].zcard("agenttel:signup:192.0.2.94") == 1


async def test_memory_drops_an_address_once_its_hour_is_over(signup_on, monkeypatch, redis_clients, redis_gets_long_to_answer):
    monkeypatch.setattr(auth_api, "_signup_redis", lambda: redis_clients[0])
    async with _peer(PROXY) as http:
        await _signup(http, "192.0.2.88")
        assert list(auth_api._signup_attempts) == ["192.0.2.88"]
        later = time.monotonic() + 3601
        monkeypatch.setattr(auth_api, "time", SimpleNamespace(time=time.time, monotonic=lambda: later))
        await _signup(http, "192.0.2.89")

    assert list(auth_api._signup_attempts) == ["192.0.2.89"]


async def test_the_warnings_name_an_error_that_has_no_text(
    signup_on, monkeypatch, redis_clients, redis_gets_long_to_answer, caplog,
):
    async def no_answer(*_):
        raise TimeoutError

    unsteady = _Unsteady(redis_clients[0], [COUNTED] * LIMIT + [LOST])
    unsteady.zrem = no_answer
    monkeypatch.setattr(auth_api, "_signup_redis", lambda: unsteady)
    with caplog.at_level(logging.WARNING, logger=auth_api.logger.name):
        async with _peer(PROXY) as http:
            for _ in range(LIMIT + 1):
                await _signup(http, "192.0.2.90")

    assert [r.getMessage() for r in caplog.records if r.name == auth_api.logger.name] == [
        "Sign-up limit: Redis didn't count (TimeoutError); counting in this process",
        "Sign-up limit: a refused attempt may stay counted in Redis (TimeoutError)",
    ]


# --- no Redis to count in ---------------------------------------------------------------------------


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


async def test_a_redis_that_never_answers_leaves_a_limit_of_five_and_a_short_wait(signup_on, monkeypatch):
    """The wait is the limit's own second, not the client's 30. Hashing is stubbed: it isn't part of that wait."""
    import redis.asyncio as aioredis

    monkeypatch.setattr(JWTManager, "hash_password", staticmethod(lambda password: "not a hash"))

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
    assert max(took) < 10  # a second or two, with room for a slow machine
