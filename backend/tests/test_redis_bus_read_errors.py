"""What the bus's reader logs when a read fails, and that it reads again.

    the read times out (Redis, or this process, stalled past the client's command timeout)
        ──▶ one line with redis-py's text, no traceback, and the reader reads again
    a stream or its consumer group is gone (NOGROUP, or UNBLOCKED from a Redis older than 7.2)
        ──▶ one line, every topic's group created again, and the reader reads again at once
    a group that can't be created
        ──▶ one line for a run of failures, and a wait before the next try, so the reader doesn't spin
    taking over unacknowledged entries fails
        ──▶ one line for a run of failures, the other streams are still taken over, and the reads go on
    anything else (a WRONGTYPE, a bug in a handler's path)
        ──▶ the traceback
    Redis is down
        ──▶ one line, no traceback
    the same failure again, until a read works
        ──▶ nothing more; a different one is logged once too, and so is the first read that works
"""

from __future__ import annotations

import asyncio
import logging

import pytest
from redis.exceptions import AuthenticationError, ResponseError
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from agenttel_server.platform.bus import redis_bus
from agenttel_server.platform.bus.redis_bus import RedisBus

pytestmark = pytest.mark.timeout(10)


class _FailingOnce:
    """A Redis client whose XREADGROUP number ``fail_at`` raises ``error``; the one after
    ``reads_before_end`` ends the reader. Group creates answer as ``create`` says (None: created)."""

    def __init__(self, bus: RedisBus, error: Exception | None, create: Exception | None = None,
                 reads_before_end: int = 1, fail_at: int = 1) -> None:
        self.bus, self.error, self.create, self.reads_before_end = bus, error, create, reads_before_end
        self.fail_at = fail_at
        self.reads, self.creates, self.claims = 0, [], 0
        self.claim_error: Exception | None = None
        self.claim_replies: dict[str, list] = {}  # by stream, in place of an empty reply
        self.consumers: list[dict] = []
        self.removed: list[str] = []
        self.dropped = 0  # what XGROUP DELCONSUMER answers: the pending entries it dropped

    async def xautoclaim(self, name: str, groupname: str, consumername: str, min_idle_time: int,
                         start_id: str = "0-0", count: int | None = None) -> list:
        self.claims += 1
        reply = self.claim_replies.get(name)
        if isinstance(reply, Exception):
            raise reply
        if self.claim_error is not None:
            raise self.claim_error
        return reply or ["0-0", [], []]

    async def xinfo_consumers(self, name: str, groupname: str) -> list:
        return self.consumers

    async def xgroup_delconsumer(self, name: str, groupname: str, consumername: str) -> int:
        self.removed.append(consumername)
        return self.dropped

    async def xgroup_create(self, name: str, groupname: str, **options: object) -> bool:
        assert (groupname, options) == (self.bus._consumer_group, {"id": "0", "mkstream": True})
        self.creates.append(name)
        if self.create is not None:
            raise self.create
        return True

    async def xreadgroup(self, *args: object, **kwargs: object) -> list:
        self.reads += 1
        if self.reads == self.fail_at and self.error is not None:
            raise self.error
        if self.reads > self.reads_before_end:
            self.bus._running = False
        return []


async def _read_until_stopped(monkeypatch, error: Exception | None, *, topics: tuple[str, ...] = ("a-topic",),
                              create: Exception | None = None, retry: float = 0,
                              reads_before_end: int = 1, fail_at: int = 1) -> _FailingOnce:
    monkeypatch.setattr(redis_bus, "READ_RETRY_SECONDS", retry, raising=False)
    bus = RedisBus()
    client = _FailingOnce(bus, error, create, reads_before_end, fail_at)
    monkeypatch.setattr(bus, "_redis", lambda: client)
    for topic in topics:
        bus._subscribers[topic].append(lambda message: None)
    bus._running = True
    await asyncio.wait_for(bus._listen_loop(), 5)
    return client


WORKS_AGAIN = "Reading Redis streams works again"


def _ours(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == redis_bus.__name__ and r.levelno >= logging.INFO]


async def test_a_read_that_times_out_is_one_line_and_read_again(monkeypatch, caplog):
    with caplog.at_level(logging.DEBUG, logger=redis_bus.__name__):
        client = await _read_until_stopped(monkeypatch, RedisTimeoutError("Timeout reading from redis:6379"))
    assert client.reads == 2
    [record, again] = _ours(caplog)
    assert (again.levelno, again.getMessage()) == (logging.INFO, WORKS_AGAIN)
    assert record.levelno == logging.WARNING
    assert record.exc_info is None and "Traceback" not in caplog.text
    assert record.getMessage() == "Reading Redis streams timed out (Timeout reading from redis:6379) — retrying"


async def test_any_other_read_error_keeps_its_traceback(monkeypatch, caplog):
    with caplog.at_level(logging.DEBUG, logger=redis_bus.__name__):
        client = await _read_until_stopped(
            monkeypatch, ResponseError("WRONGTYPE Operation against a key holding the wrong kind of value"))
    assert client.reads == 2
    [record, again] = _ours(caplog)
    assert (again.levelno, again.getMessage()) == (logging.INFO, WORKS_AGAIN)
    assert record.levelno == logging.WARNING
    assert record.getMessage() == "Error reading Redis streams — retrying"
    assert record.exc_info is not None and record.exc_info[0] is ResponseError


async def _read_in_turn(monkeypatch, caplog, *outcomes: Exception | None) -> list[tuple[str, bool]]:
    """What the reader logs over reads that end so in turn (None: it works), each with whether it has a traceback."""
    monkeypatch.setattr(redis_bus, "READ_RETRY_SECONDS", 0)
    bus = RedisBus()
    client = _FailingOnce(bus, None)
    left = list(outcomes)

    async def read(*args: object, **kwargs: object) -> list:
        outcome = left.pop(0)
        bus._running = bool(left)
        if outcome is not None:
            raise outcome
        return []

    client.xreadgroup = read
    monkeypatch.setattr(bus, "_redis", lambda: client)
    bus._subscribers["a-topic"].append(lambda message: None)
    bus._running = True
    with caplog.at_level(logging.DEBUG, logger=redis_bus.__name__):
        await asyncio.wait_for(bus._listen_loop(), 5)
    assert left == []  # every read was tried: a failure that isn't logged is still retried
    return [(r.getMessage(), r.exc_info is not None) for r in _ours(caplog)]


async def test_an_outage_is_one_line_and_so_is_its_end(monkeypatch, caplog):
    down = [RedisConnectionError("Error 111 connecting to redis:6379.")] * 4
    assert await _read_in_turn(monkeypatch, caplog, None, *down, None, None, *down, None) == [
        ("Error reading Redis streams (Error 111 connecting to redis:6379.) — retrying", False),
        (WORKS_AGAIN, False),
    ] * 2  # the next outage is logged again


async def test_another_error_that_starts_during_an_outage_is_logged_too(monkeypatch, caplog):
    down, slow = RedisConnectionError("Error 111 connecting to redis:6379."), RedisTimeoutError("Timeout connecting to server")
    login = AuthenticationError("invalid username-password pair or user is disabled.")  # a ConnectionError to redis-py
    wrong, refused = ResponseError("WRONGTYPE Operation against a key"), ResponseError("NOPERM this user has no permissions")
    outcomes = [down, slow, down, slow, login, login, wrong, wrong, refused, down, wrong, None]
    assert await _read_in_turn(monkeypatch, caplog, *outcomes) == [
        ("Error reading Redis streams (Error 111 connecting to redis:6379.) — retrying", False),
        ("Reading Redis streams timed out (Timeout connecting to server) — retrying", False),
        ("Error reading Redis streams (invalid username-password pair or user is disabled.) — retrying", False),
        ("Error reading Redis streams — retrying", True),
        ("Error reading Redis streams — retrying", True),
        (WORKS_AGAIN, False),
    ]


async def test_connection_errors_of_one_type_are_told_apart(monkeypatch, caplog):
    # redis-py raises a plain ConnectionError for each: Redis came back with a bad certificate, then its name went.
    texts = ["Error 111 connecting to redis:6379. Connect call failed.",
             "Error 1 connecting to redis:6379. [SSL] record layer failure.",
             "Error -3 connecting to redis:6379. Temporary failure in name resolution."]
    outcomes = [RedisConnectionError(text) for text in texts for _ in range(3)]
    assert await _read_in_turn(monkeypatch, caplog, *outcomes, None) == [
        *[(f"Error reading Redis streams ({text}) — retrying", False) for text in texts],
        (WORKS_AGAIN, False),
    ]


async def test_an_outage_at_startup_is_logged_as_one_that_starts_later(monkeypatch, caplog):
    # The reader creates the groups before it first reads, so there it is the creates that fail.
    monkeypatch.setattr(redis_bus, "READ_RETRY_SECONDS", 0)
    bus = RedisBus()
    client = _FailingOnce(bus, RedisConnectionError("Error 111 connecting to redis:6379."), reads_before_end=2)
    down = RedisConnectionError("Error 111 connecting to redis:6379.")
    login = AuthenticationError("invalid username-password pair or user is disabled.")
    left = [down, down, login, login, down, None]

    async def create(*args: object, **kwargs: object) -> bool:
        outcome = left.pop(0)
        if outcome is not None:
            raise outcome
        return True

    client.xgroup_create = create
    monkeypatch.setattr(bus, "_redis", lambda: client)
    bus._subscribers["a-topic"].append(lambda message: None)
    bus._running = True
    with caplog.at_level(logging.DEBUG, logger=redis_bus.__name__):
        await asyncio.wait_for(bus._listen_loop(), 5)
    assert left == [] and client.reads == 3
    # The first read fails as the creates did, so it adds no line.
    could_not = "Could not create consumer group for Redis stream agenttel:stream:a-topic"
    assert [(r.getMessage(), r.exc_info) for r in _ours(caplog)] == [
        (f"{could_not} (Error 111 connecting to redis:6379.)", None),
        (f"{could_not} (invalid username-password pair or user is disabled.)", None),
        (WORKS_AGAIN, None),
    ]


@pytest.mark.parametrize("reply", [
    "NOGROUP No such key 'agenttel:stream:a-topic' or consumer group 'agenttel-agents' in XREADGROUP with GROUP option",
    "UNBLOCKED the stream key no longer exists",
])
async def test_a_lost_group_is_created_again_for_every_topic_and_read_at_once(monkeypatch, caplog, reply):
    # The second read fails. A wait after it would outlast the test's 5 s: the reader must read again at once.
    with caplog.at_level(logging.DEBUG, logger=redis_bus.__name__):
        client = await _read_until_stopped(
            monkeypatch, ResponseError(reply), topics=("a-topic", "b-topic"), retry=30, reads_before_end=2, fail_at=2)
    streams = [redis_bus.STREAM_PREFIX + t for t in ("a-topic", "b-topic")]
    assert client.creates == streams + streams  # before the first read, and again after the error
    assert client.reads == 3
    [record] = _ours(caplog)
    assert record.levelno == logging.WARNING and record.exc_info is None
    assert record.getMessage() == f"A Redis stream lost its consumer group ({reply}) — creating the groups again"


async def test_a_client_unblock_is_not_a_lost_group(monkeypatch, caplog):
    # CLIENT UNBLOCK ... ERROR also answers UNBLOCKED: the groups are still there, so none is created again.
    with caplog.at_level(logging.DEBUG, logger=redis_bus.__name__):
        client = await _read_until_stopped(
            monkeypatch, ResponseError("UNBLOCKED client unblocked via CLIENT UNBLOCK"), reads_before_end=2)
    assert client.creates == [redis_bus.STREAM_PREFIX + "a-topic"]
    assert [r.getMessage() for r in _ours(caplog)] == ["Error reading Redis streams — retrying", WORKS_AGAIN]


async def test_a_group_that_is_already_there_is_not_logged(monkeypatch, caplog):
    with caplog.at_level(logging.DEBUG, logger=redis_bus.__name__):
        client = await _read_until_stopped(
            monkeypatch, None, create=ResponseError("BUSYGROUP Consumer Group name already exists"))
    assert client.creates == [redis_bus.STREAM_PREFIX + "a-topic"]
    assert client.reads == 2
    assert _ours(caplog) == []


async def test_a_create_that_keeps_failing_waits_and_never_reads(monkeypatch, caplog):
    monkeypatch.setattr(redis_bus, "READ_RETRY_SECONDS", 0.1, raising=False)
    bus = RedisBus()
    client = _FailingOnce(bus, None, create=RedisConnectionError("Error connecting to redis:6379."))
    monkeypatch.setattr(bus, "_redis", lambda: client)
    bus._subscribers["a-topic"].append(lambda message: None)
    bus._running = True
    with caplog.at_level(logging.DEBUG, logger=redis_bus.__name__):
        loop = asyncio.ensure_future(bus._listen_loop())
        await asyncio.sleep(0.45)
        bus._running = False
        await asyncio.wait_for(loop, 1)
    assert client.reads == 0
    assert 3 <= len(client.creates) <= 6  # one try per wait, not a busy loop
    # One line for the run of failures: Redis may be down for a while.
    [record] = _ours(caplog)
    assert record.levelno == logging.WARNING and record.exc_info is None
    assert record.getMessage() == (
        "Could not create consumer group for Redis stream agenttel:stream:a-topic (Error connecting to redis:6379.)")


async def test_a_group_lost_again_right_after_it_was_created_waits(monkeypatch):
    # Every read says NOGROUP, each right after the groups were created: the reader waits before each create.
    monkeypatch.setattr(redis_bus, "READ_RETRY_SECONDS", 0.1, raising=False)
    bus = RedisBus()
    client = _FailingOnce(bus, None)

    async def nogroup(*args: object, **kwargs: object) -> list:
        client.reads += 1
        raise ResponseError("NOGROUP No such key")

    client.xreadgroup = nogroup
    monkeypatch.setattr(bus, "_redis", lambda: client)
    bus._subscribers["a-topic"].append(lambda message: None)
    bus._running = True
    loop = asyncio.ensure_future(bus._listen_loop())
    await asyncio.sleep(0.45)
    bus._running = False
    await asyncio.wait_for(loop, 1)
    assert 3 <= client.reads <= 6


async def test_a_claim_that_keeps_failing_is_logged_once_and_the_reads_go_on(monkeypatch, caplog):
    monkeypatch.setattr(redis_bus, "READ_RETRY_SECONDS", 0, raising=False)
    monkeypatch.setattr(redis_bus, "CLAIM_EVERY_SECONDS", 0, raising=False)  # a pass before every read
    bus = RedisBus()
    client = _FailingOnce(bus, None, reads_before_end=4)
    client.claim_error = RedisConnectionError("Connection closed by server.")
    monkeypatch.setattr(bus, "_redis", lambda: client)
    bus._subscribers["a-topic"].append(lambda message: None)
    bus._running = True
    with caplog.at_level(logging.DEBUG, logger=redis_bus.__name__):
        await asyncio.wait_for(bus._listen_loop(), 5)
    assert (client.claims, client.reads) == (5, 5)
    [record] = _ours(caplog)
    assert record.levelno == logging.WARNING and record.exc_info is None
    assert record.getMessage() == (
        "Could not take over unacknowledged Redis stream entries (Connection closed by server.) — reading on")


async def test_a_claim_that_finds_the_group_lost_creates_the_groups_again(monkeypatch, caplog):
    monkeypatch.setattr(redis_bus, "READ_RETRY_SECONDS", 30, raising=False)
    bus = RedisBus()
    client = _FailingOnce(bus, None)
    client.claim_error = ResponseError("NOGROUP No such key 'agenttel:stream:a-topic' or consumer group")
    monkeypatch.setattr(bus, "_redis", lambda: client)
    bus._subscribers["a-topic"].append(lambda message: None)
    bus._running = True
    with caplog.at_level(logging.DEBUG, logger=redis_bus.__name__):
        await asyncio.wait_for(bus._listen_loop(), 5)
    # Created, claim lost it, created again, then read: the next pass is CLAIM_EVERY_SECONDS away.
    assert client.creates == [redis_bus.STREAM_PREFIX + "a-topic"] * 2
    assert (client.claims, client.reads) == (1, 2)
    [record] = _ours(caplog)
    assert record.getMessage().startswith("A Redis stream lost its consumer group (NOGROUP ")


def _claiming(monkeypatch, topics: tuple[str, ...]) -> tuple[RedisBus, _FailingOnce, list]:
    monkeypatch.setattr(redis_bus, "READ_RETRY_SECONDS", 0, raising=False)
    bus = RedisBus()
    client = _FailingOnce(bus, None)
    monkeypatch.setattr(bus, "_redis", lambda: client)
    handled: list = []

    async def dispatch(topic, fields, msg_id, rc, stream_key):
        handled.append((topic, msg_id))

    monkeypatch.setattr(bus, "_dispatch", dispatch)
    for topic in topics:
        bus._subscribers[topic].append(lambda message: None)
    bus._running = True
    return bus, client, handled


async def test_a_stream_that_cant_be_taken_over_leaves_the_others_taken_over(monkeypatch, caplog):
    bus, client, handled = _claiming(monkeypatch, ("a-topic", "b-topic"))
    client.claim_replies = {
        redis_bus.STREAM_PREFIX + "a-topic": RedisConnectionError("Connection closed by server."),
        redis_bus.STREAM_PREFIX + "b-topic": ["0-0", [("5-0", {"data": "{}"})], []],
    }
    with caplog.at_level(logging.DEBUG, logger=redis_bus.__name__):
        await asyncio.wait_for(bus._listen_loop(), 5)
    assert handled == [("b-topic", "5-0")]
    messages = [r.getMessage() for r in _ours(caplog)]
    assert messages == [
        "Could not take over unacknowledged Redis stream entries (Connection closed by server.) — reading on",
        "Took over 1 unacknowledged Redis stream entries (0 more were trimmed)",
    ]


async def test_an_entry_trimmed_on_redis_6_is_counted_and_not_run(monkeypatch, caplog):
    # Redis 6.2 answers an entry trimmed from the stream with nil, where 7 lists its id apart.
    bus, client, handled = _claiming(monkeypatch, ("a-topic",))
    client.claim_replies = {redis_bus.STREAM_PREFIX + "a-topic": ["0-0", [(None, None), ("7-0", {"data": "{}"})]]}
    with caplog.at_level(logging.DEBUG, logger=redis_bus.__name__):
        await asyncio.wait_for(bus._listen_loop(), 5)
    assert handled == [("a-topic", "7-0")]
    assert [r.getMessage() for r in _ours(caplog)] == [
        "Took over 1 unacknowledged Redis stream entries (1 more were trimmed)"]


async def test_removing_a_consumer_that_took_entries_meanwhile_says_so(monkeypatch, caplog):
    # It had nothing pending when listed, then read again before the removal: its entries are dropped.
    monkeypatch.setattr(redis_bus, "CONSUMER_MAX_IDLE_MS", 1000, raising=False)
    bus, client, _ = _claiming(monkeypatch, ("a-topic",))
    client.consumers = [{"name": "gone", "pending": 0, "idle": 5000}, {"name": bus._consumer_name, "pending": 0, "idle": 9000}]
    client.dropped = 2
    with caplog.at_level(logging.DEBUG, logger=redis_bus.__name__):
        await asyncio.wait_for(bus._listen_loop(), 5)
    assert client.removed == ["gone"]
    [record] = _ours(caplog)
    assert record.levelno == logging.WARNING
    assert record.getMessage() == ("Removed consumer gone from Redis stream agenttel:stream:a-topic with 2 pending "
                                   "entries, which no reader will take over")


async def test_a_failed_consumer_removal_is_logged_as_a_failed_pass(monkeypatch, caplog):
    bus, client, _ = _claiming(monkeypatch, ("a-topic",))

    async def broken(name: str, groupname: str) -> list:
        raise RedisConnectionError("Connection closed by server.")

    client.xinfo_consumers = broken
    with caplog.at_level(logging.DEBUG, logger=redis_bus.__name__):
        await asyncio.wait_for(bus._listen_loop(), 5)
    assert client.reads == 2
    assert [r.getMessage() for r in _ours(caplog)] == [
        "Could not take over unacknowledged Redis stream entries (Connection closed by server.) — reading on"]
