"""What the bus's reader logs when a read fails, and that it reads again.

    the read times out (Redis, or this process, stalled past the client's command timeout)
        ──▶ one line with redis-py's text, no traceback, and the reader reads again
    a stream or its consumer group is gone (NOGROUP, or UNBLOCKED from a Redis older than 7.2)
        ──▶ one line, every topic's group created again, and the reader reads again at once
    a group that can't be created
        ──▶ one line for a run of failures, and a wait before the next try, so the reader doesn't spin
    anything else (a WRONGTYPE, a bug in a handler's path)
        ──▶ the traceback, as before
"""

from __future__ import annotations

import asyncio
import logging

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import ResponseError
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
        self.reads, self.creates = 0, []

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


def _ours(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == redis_bus.__name__ and r.levelno >= logging.INFO]


async def test_a_read_that_times_out_is_one_line_and_read_again(monkeypatch, caplog):
    with caplog.at_level(logging.DEBUG, logger=redis_bus.__name__):
        client = await _read_until_stopped(monkeypatch, RedisTimeoutError("Timeout reading from redis:6379"))
    assert client.reads == 2
    [record] = _ours(caplog)
    assert record.levelno == logging.WARNING
    assert record.exc_info is None and "Traceback" not in caplog.text
    assert record.getMessage() == "Reading Redis streams timed out (Timeout reading from redis:6379) — retrying"


async def test_any_other_read_error_keeps_its_traceback(monkeypatch, caplog):
    with caplog.at_level(logging.DEBUG, logger=redis_bus.__name__):
        client = await _read_until_stopped(
            monkeypatch, ResponseError("WRONGTYPE Operation against a key holding the wrong kind of value"))
    assert client.reads == 2
    [record] = _ours(caplog)
    assert record.levelno == logging.WARNING
    assert record.getMessage() == "Error reading Redis streams — retrying"
    assert record.exc_info is not None and record.exc_info[0] is ResponseError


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
    [record] = _ours(caplog)
    assert record.getMessage() == "Error reading Redis streams — retrying"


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
