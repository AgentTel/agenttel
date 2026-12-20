"""The shared Redis client after Redis restarts: no command fails on a connection that died with the
old server, and while Redis is down every caller still fails at once.

Each test has a RedisClient of its own, with a name of its own, and kills only its own connections
from the server's end (CLIENT KILL ID), as a restart does: the shared client is opened and closed by
other tests. A restart itself is a proxy in front of the test Redis that stops and starts again on
the same port.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import time
import uuid
from collections.abc import Awaitable, Callable
from unittest.mock import AsyncMock
from urllib.parse import urlsplit, urlunsplit

import pytest
import redis.asyncio as aioredis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import RedisError
from redis.exceptions import TimeoutError as RedisTimeoutError

from agenttel_server.auth import ws_tickets
from agenttel_server.auth.ws_tickets import RedisTicketStore, TicketStoreUnavailableError, WsTicket
from agenttel_server.config import settings
from agenttel_server.platform import redis_client as redis_client_module
from agenttel_server.platform.bus import create_bus, redis_bus
from agenttel_server.platform.bus.redis_bus import RedisBus
from agenttel_server.platform.redis_client import RedisClient, build_client

pytestmark = pytest.mark.timeout(30)

TICKET = WsTicket("a-user", "a-tenant", 1_900_000_000.0)
AT_ONCE = 0.25  # seconds: how long a caller may take to fail while Redis is down
_KEYS = "agenttel:test-reconnect:"
_TOPICS = "test-reconnect-"
_TICKETS = "reconnect-"  # what this file's ticket digests start with


def _key() -> str:
    return f"{_KEYS}{uuid.uuid4().hex}"


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
async def admin():
    """A plain client of the test Redis: it kills our connections and reads what reached the server."""
    client = aioredis.from_url(settings.redis_url, decode_responses=True)
    yield client
    for pattern in (f"{_KEYS}*", f"{redis_bus.STREAM_PREFIX}{_TOPICS}*", f"agenttel:ws-ticket:{_TICKETS}*"):
        async for key in client.scan_iter(match=pattern):
            await client.delete(key)
    await client.aclose()


@pytest.fixture
def name() -> str:
    """What CLIENT LIST calls this test's connections."""
    return f"agenttel-test-{uuid.uuid4().hex[:12]}"


@pytest.fixture
async def ours(name):
    """A RedisClient of this test's own, connected as startup connects the shared one."""
    rc = RedisClient()
    await rc.initialize(settings.redis_url, client_name=name)
    assert rc.configured
    yield rc
    await rc.close()


async def fill(rc: RedisClient, n: int = 5) -> None:
    """Open n pooled connections: n commands at once hold one each (BLPOP waits 0.2 s on an empty key)."""
    key = _key()
    await asyncio.gather(*(rc.client.blpop([key], timeout=0.2) for _ in range(n)))


async def listed(admin, name: str) -> list[dict]:
    return [entry for entry in await admin.client_list(_type="normal") if entry.get("name") == name]


async def kill_ours(admin, name: str) -> int:
    """Close every connection of ours from the server's end, as a Redis restart does. How many it closed."""
    killed = 0
    for entry in await listed(admin, name):
        killed += await admin.client_kill_filter(_id=entry["id"])
    return killed


async def saw_its_end(connection) -> bool:
    """Whether this process has read the end of a socket its server closed, as the pool's check on a
    connection it hands out reads it: redis-py 8.1's can_read() says True, 8.2's raises (redis-py #4260)."""
    try:
        return await connection.can_read()
    except RedisConnectionError:
        return True


async def blocked_read(admin, name: str) -> dict:
    """Our connection that the server holds in a blocked XREADGROUP."""
    for _ in range(200):
        for entry in await listed(admin, name):
            if entry.get("cmd") == "xreadgroup" and "b" in entry.get("flags", ""):
                return entry
        await asyncio.sleep(0.02)
    raise AssertionError("no XREADGROUP of ours is blocked on the server")


async def round_trip(store: RedisTicketStore) -> None:
    """A ticket kept and taken once, as POST /api/auth/ws-ticket and then its socket do."""
    digest = f"{_TICKETS}{uuid.uuid4().hex}"
    await store.put(digest, TICKET, 30)
    assert await store.take(digest) == TICKET
    assert await store.take(digest) is None


async def fails_at_once(call: Callable[[], Awaitable[object]], error: type[BaseException]) -> None:
    started = time.monotonic()
    with pytest.raises(error):
        await call()
    assert time.monotonic() - started < AT_ONCE


class RestartingRedis:
    """The test Redis behind a TCP proxy on 127.0.0.1 that stops and starts on the same port.

    Stopping closes the listener and every connection through it, so each of the client's sockets gets
    the end a dying server sends, and nothing answers until it starts again. ``mute_open()`` drops the
    server's replies on the connections open now: a command sent on one runs, and its client hears
    nothing, while a connection opened after it, a retry's among them, is heard.
    """

    def __init__(self) -> None:
        target = urlsplit(settings.redis_url)
        self._target = (target.hostname, target.port or 6379)
        self.port = 0
        self._server: asyncio.Server | None = None
        self._writers: set[asyncio.StreamWriter] = set()
        self._clients: set[asyncio.StreamWriter] = set()  # our end of each client's connection
        self._muted: set[asyncio.StreamWriter] = set()

    @property
    def url(self) -> str:
        target = urlsplit(settings.redis_url)
        auth = target.netloc.rpartition("@")[0]
        where = f"127.0.0.1:{self.port}"
        return urlunsplit(target._replace(netloc=f"{auth}@{where}" if auth else where))

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", self.port)
        self.port = self._server.sockets[0].getsockname()[1]

    def mute_open(self) -> None:
        self._muted = set(self._clients)

    def unmute(self) -> None:
        self._muted = set()

    async def stop(self) -> None:
        if self._server is None:
            return
        self._server.close()
        for writer in list(self._writers):
            writer.close()
        await asyncio.wait_for(self._server.wait_closed(), 5)
        self._server = None

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            up_reader, up_writer = await asyncio.open_connection(*self._target)
        except OSError:
            writer.close()
            return
        pair = {writer, up_writer}
        self._writers |= pair
        self._clients.add(writer)
        try:
            await asyncio.gather(self._pipe(reader, up_writer), self._pipe(up_reader, writer, replies=True))
        finally:
            self._writers -= pair
            self._clients.discard(writer)

    async def _pipe(self, source: asyncio.StreamReader, sink: asyncio.StreamWriter, replies: bool = False) -> None:
        try:
            while data := await source.read(65536):
                if replies and sink in self._muted:
                    continue
                sink.write(data)
                await sink.drain()
        except OSError:
            pass
        finally:
            sink.close()


@pytest.fixture
async def restarting():
    proxy = RestartingRedis()
    await proxy.start()
    yield proxy
    await proxy.stop()


# --- how the shared client is built ----------------------------------------------------------------


async def test_the_shared_client_is_built_for_a_redis_that_restarts(ours, name):
    pool = ours.client.connection_pool
    # Off, so the pool checks that a connection's server hasn't closed it before handing it out.
    assert not pool.maint_notifications_enabled()

    connection = pool.make_connection()  # as the pool makes each one, unconnected
    # One more try, with no wait, on a ConnectionError only: never on a timeout.
    assert connection.retry == Retry(NoBackoff(), 1, supported_errors=(RedisConnectionError,))
    assert connection.socket_connect_timeout == 2.0
    assert connection.socket_timeout == 5.0
    assert connection.socket_keepalive is True
    assert connection.health_check_interval == 0
    assert connection.client_name == name
    # The socket waits longer than the bus's blocked read does.
    assert connection.socket_timeout > redis_bus.READ_BLOCK_MS / 1000


async def test_a_redis_user_that_may_not_name_its_connections_still_gets_redis(admin):
    """The shared client sends no CLIENT SETNAME, which an ACL without ``client`` refuses."""
    user, password = f"agenttel-test-{uuid.uuid4().hex[:12]}", uuid.uuid4().hex
    await admin.acl_setuser(
        user, enabled=True, passwords=[f"+{password}"], categories=["+@all"], commands=["-client"],
        keys=["*"], channels=["*"],
    )
    target = urlsplit(settings.redis_url)
    url = urlunsplit(target._replace(netloc=f"{user}:{password}@{target.hostname}:{target.port or 6379}"))
    rc = RedisClient()
    try:
        named = build_client(url, client_name="agenttel-test-named")
        try:
            with pytest.raises(RedisError):  # a name would have cost every connection
                await named.ping()
        finally:
            await named.aclose()

        await rc.initialize(url)
        assert rc.configured
        await round_trip(RedisTicketStore(lambda: rc.client))
    finally:
        await rc.close()
        await admin.acl_deluser(user)


@pytest.mark.parametrize(
    ("query", "warning"),
    [
        ("", None),
        ("?socket_timeout=10&socket_connect_timeout=1", None),
        ("?retry_on_timeout=true", "REDIS_URL sets retry_on_timeout"),
        ("?socket_timeout=1", "REDIS_URL sets socket_timeout=1.0"),
    ],
)
async def test_a_redis_url_that_undoes_these_settings_is_warned_about(query, warning, caplog):
    """REDIS_URL's query string wins over build_client's settings, as redis-py's from_url documents."""
    with caplog.at_level(logging.WARNING, logger=redis_client_module.__name__):
        client = build_client(f"redis://127.0.0.1:{_free_port()}/0{query}")
    await client.aclose()
    warned = [record.getMessage() for record in caplog.records if record.name == redis_client_module.__name__]
    if warning is None:
        assert warned == []
    else:
        assert len(warned) == 1 and warning in warned[0]


# --- after every pooled connection has died ---------------------------------------------------------


@pytest.mark.parametrize("pause", [0, 0.2])
async def test_tickets_come_through_when_every_pooled_connection_has_died(ours, admin, name, pause):
    store = RedisTicketStore(lambda: ours.client)
    await fill(ours)
    assert await kill_ours(admin, name) >= 5
    await asyncio.sleep(pause)

    await asyncio.gather(*(round_trip(store) for _ in range(5)))


async def test_a_connection_its_server_closed_is_replaced_before_a_command_is_sent(ours, admin, name):
    """The pool's own check when it hands a connection out, with no retry to fall back on."""
    pool = ours.client.connection_pool
    await fill(ours)
    pool.set_retry(Retry(NoBackoff(), 0))  # the connections it has now can't retry
    assert await kill_ours(admin, name) >= 5
    for _ in range(250):  # until this process has read each pooled socket's end
        if all([await saw_its_end(connection) for connection in pool._available_connections]):
            break
        await asyncio.sleep(0.02)
    else:
        raise AssertionError("the pooled sockets never saw their server close them")

    async def set_and_take() -> None:
        key = _key()
        assert await ours.client.set(key, "v", ex=30)
        assert await ours.client.getdel(key) == "v"

    await asyncio.gather(*(set_and_take() for _ in range(5)))


async def test_a_command_whose_connection_dies_under_it_is_sent_again(ours, admin, name):
    """The retry: the bus's blocked read is cut, and the read is made again on a new socket."""
    stream = _key()
    await admin.xgroup_create(stream, "readers", id="0", mkstream=True)
    read = asyncio.ensure_future(ours.client.xreadgroup("readers", "a-reader", {stream: ">"}, count=1, block=3000))
    try:
        assert await admin.client_kill_filter(_id=(await blocked_read(admin, name))["id"]) == 1
        await admin.xadd(stream, {"n": "1"})

        results = await asyncio.wait_for(read, 4)
    finally:
        read.cancel()
    assert [(key, [fields for _, fields in entries]) for key, entries in results] == [(stream, [{"n": "1"}])]


@pytest.mark.parametrize("transaction", [False, True])
async def test_pipelines_and_scans_come_through_when_every_pooled_connection_has_died(ours, admin, name, transaction):
    """The ingest counters and the sketches send pipelines without MULTI, agent memory with it: each counts once."""
    key = _key()
    await fill(ours)
    assert await kill_ours(admin, name) >= 5

    async def count() -> None:
        async with ours.client.pipeline(transaction=transaction) as pipe:
            await pipe.hincrby(key, "n", 1).expire(key, 60).execute()

    await asyncio.gather(*(count() for _ in range(5)))
    assert await admin.hget(key, "n") == "5"
    assert [found async for found in ours.client.scan_iter(match=key)] == [key]


async def test_the_bus_publishes_and_reads_across_connections_that_died(ours, admin, name, monkeypatch, caplog):
    monkeypatch.setattr(redis_client_module, "redis_client", ours)
    topic = f"{_TOPICS}{uuid.uuid4().hex}"
    publisher, reader = RedisBus(), RedisBus()
    # The group first, so the reader's first read can't come before it.
    await admin.xgroup_create(redis_bus.STREAM_PREFIX + topic, reader._consumer_group, id="0", mkstream=True)
    received: asyncio.Queue[dict] = asyncio.Queue()
    reader.subscribe(topic, lambda message: received.put_nowait(message.payload))
    try:
        with caplog.at_level(logging.WARNING, logger=redis_bus.__name__):
            await publisher.publish(topic, {"n": 1}, sender="a")
            assert await asyncio.wait_for(received.get(), 5) == {"n": 1}
            await blocked_read(admin, name)
            await fill(ours)
            assert await kill_ours(admin, name) >= 5  # the reader's blocked read among them

            await publisher.publish(topic, {"n": 2}, sender="a")
            # Sooner than the 2 s the reader waits after an error.
            assert await asyncio.wait_for(received.get(), 1) == {"n": 2}
    finally:
        await reader.stop()
    assert "Failed to publish to Redis stream" not in caplog.text
    assert "Error reading Redis streams" not in caplog.text


# --- a restart, end to end --------------------------------------------------------------------------


async def test_while_redis_restarts_callers_fail_at_once_and_after_it_every_one_comes_back(
    restarting, admin, name, monkeypatch, caplog,
):
    rc = RedisClient()
    await rc.initialize(restarting.url, client_name=name)
    assert rc.configured
    monkeypatch.setattr(redis_client_module, "redis_client", rc)
    store = RedisTicketStore(lambda: rc.client)
    bus = RedisBus()
    topic = f"{_TOPICS}{uuid.uuid4().hex}"
    try:
        await round_trip(store)
        await fill(rc)

        await restarting.stop()
        digest = f"{_TICKETS}{uuid.uuid4().hex}"
        # 503 for a ticket, 4001 for a socket.
        await fails_at_once(lambda: store.put(digest, TICKET, 30), TicketStoreUnavailableError)
        await fails_at_once(lambda: store.take(digest), TicketStoreUnavailableError)
        with caplog.at_level(logging.WARNING, logger=redis_bus.__name__):
            started = time.monotonic()
            await bus.publish(topic, {"n": 1}, sender="a")
            assert time.monotonic() - started < AT_ONCE
        assert "Failed to publish to Redis stream" in caplog.text
        caplog.clear()

        await restarting.start()
        with caplog.at_level(logging.WARNING, logger=redis_bus.__name__):
            for _ in range(10):
                await round_trip(store)
            await asyncio.gather(*(round_trip(store) for _ in range(5)))
            await bus.publish(topic, {"n": 2}, sender="a")
        assert "Failed to publish to Redis stream" not in caplog.text
        # The publish made while Redis was down never reached it, and the one after it reached it once.
        assert [fields["payload"] for _, fields in await admin.xrange(redis_bus.STREAM_PREFIX + topic)] == ['{"n": 2}']
    finally:
        await rc.close()


async def test_a_command_that_times_out_is_never_sent_again(restarting, admin, name, monkeypatch):
    """A timeout can mean the server ran the command, and an XADD or an HINCRBY sent again counts twice."""
    monkeypatch.setattr(redis_client_module, "COMMAND_TIMEOUT_SECONDS", 0.3)
    rc = RedisClient()
    await rc.initialize(restarting.url, client_name=name)
    assert rc.configured
    key, stream = _key(), _key()
    try:
        for command in (lambda: rc.client.hincrby(key, "n", 1), lambda: rc.client.xadd(stream, {"n": "1"})):
            await rc.client.ping()  # a live connection on top of the pool
            restarting.mute_open()  # that one: a command sent again on a new connection would be heard
            try:
                with pytest.raises(RedisTimeoutError):
                    await command()
            finally:
                restarting.unmute()
    finally:
        await rc.close()
    assert await admin.hget(key, "n") == "1"
    assert await admin.xlen(stream) == 1


# --- a Redis that isn't there -----------------------------------------------------------------------


@pytest.mark.parametrize("where", ["a closed port", "a unix socket that isn't there"])
async def test_a_redis_that_isnt_there_fails_at_once(where):
    url = (
        f"redis://127.0.0.1:{_free_port()}/0" if where == "a closed port"
        else f"unix:///nonexistent-{uuid.uuid4().hex}/redis.sock"
    )
    client = build_client(url)
    try:
        await fails_at_once(lambda: client.set(_key(), "v"), RedisConnectionError)
        await fails_at_once(lambda: RedisTicketStore(lambda: client).put("d", TICKET, 30), TicketStoreUnavailableError)
    finally:
        await client.aclose()


def _spy_builds(monkeypatch) -> list:
    """Every client initialize builds, its aclose counted."""
    built = []

    def build(url: str, **kwargs):
        client = build_client(url, **kwargs)
        client.aclose = AsyncMock(wraps=client.aclose)
        built.append(client)
        return client

    monkeypatch.setattr(redis_client_module, "build_client", build)
    return built


async def test_a_redis_not_reached_at_startup_keeps_its_client(monkeypatch):
    built = _spy_builds(monkeypatch)
    rc = RedisClient()
    answered = await rc.initialize(f"redis://127.0.0.1:{_free_port()}/0")

    assert rc.configured and rc.client is built[0]  # used once Redis answers
    assert built[0].aclose.await_count == 0
    assert answered is False
    await rc.close()
    assert not rc.configured and built[0].aclose.await_count == 1


async def test_an_initialize_replaces_the_client_it_had_whether_or_not_redis_answers(monkeypatch):
    built = _spy_builds(monkeypatch)
    rc = RedisClient()
    answers = [await rc.initialize(settings.redis_url), await rc.initialize(f"redis://127.0.0.1:{_free_port()}/0")]

    assert rc.client is built[1]  # not left on the client to the earlier URL
    assert [client.aclose.await_count for client in built] == [1, 0]
    assert answers == [True, False]
    await rc.close()


async def test_a_client_that_fails_to_close_is_not_kept(monkeypatch):
    rc = RedisClient()
    broken = AsyncMock()
    broken.aclose.side_effect = OSError("socket already closed")
    rc._client = broken
    with pytest.raises(OSError):
        await rc.close()
    assert rc._client is None  # so the process reads as having no Redis


@pytest.mark.parametrize("url", ["", "not-a-redis-url"])
async def test_no_client_is_kept_without_a_usable_url(url):
    rc = RedisClient()
    assert await rc.initialize(url) is False
    assert not rc.configured and rc.client is None


async def test_a_redis_that_starts_after_this_process_is_used_without_initializing_again(admin, monkeypatch):
    late = RestartingRedis()
    await late.start()
    await late.stop()  # its port, with nothing listening: Redis isn't up yet
    rc = RedisClient()
    answered = await rc.initialize(late.url)
    assert rc.configured and answered is False
    monkeypatch.setattr(redis_client_module, "redis_client", rc)
    monkeypatch.setattr(ws_tickets, "redis_client", rc)
    client = rc.client
    topic = f"{_TOPICS}{uuid.uuid4().hex}"
    try:
        bus = create_bus()
        assert isinstance(bus, RedisBus)
        store = ws_tickets.create_ticket_store()
        assert isinstance(store, RedisTicketStore)
        await fails_at_once(lambda: store.put(f"{_TICKETS}{uuid.uuid4().hex}", TICKET, 30), TicketStoreUnavailableError)

        await late.start()
        await round_trip(store)
        await bus.publish(topic, {"n": 1}, sender="a")
        assert len(await admin.xrange(redis_bus.STREAM_PREFIX + topic)) == 1
        assert rc.client is client  # the client kept at startup, never built again
    finally:
        await rc.close()
        await late.stop()
