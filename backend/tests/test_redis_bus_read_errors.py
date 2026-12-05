"""What the bus's reader logs when a read fails, and that it reads again.

    the read times out (Redis, or this process, stalled past the client's command timeout)
        ──▶ one line with redis-py's text, no traceback, and the reader reads again
    anything else (a NOGROUP, a bug in a handler's path)
        ──▶ the traceback, as before
"""

from __future__ import annotations

import asyncio
import logging

import pytest
from redis.exceptions import ResponseError
from redis.exceptions import TimeoutError as RedisTimeoutError

from agenttel_server.platform.bus import redis_bus
from agenttel_server.platform.bus.redis_bus import RedisBus

pytestmark = pytest.mark.timeout(10)


class _FailingOnce:
    """A Redis client whose first XREADGROUP raises ``error``; the next one ends the reader."""

    def __init__(self, bus: RedisBus, error: Exception) -> None:
        self.bus, self.error, self.reads = bus, error, 0

    async def xreadgroup(self, *args: object, **kwargs: object) -> list:
        self.reads += 1
        if self.reads == 1:
            raise self.error
        self.bus._running = False
        return []


async def _read_until_stopped(monkeypatch, error: Exception) -> _FailingOnce:
    monkeypatch.setattr(redis_bus, "READ_RETRY_SECONDS", 0, raising=False)
    bus = RedisBus()
    client = _FailingOnce(bus, error)
    monkeypatch.setattr(bus, "_redis", lambda: client)
    bus._subscribers["a-topic"].append(lambda message: None)
    bus._running = True
    await asyncio.wait_for(bus._listen_loop(), 5)
    return client


async def test_a_read_that_times_out_is_one_line_and_read_again(monkeypatch, caplog):
    with caplog.at_level(logging.DEBUG, logger=redis_bus.__name__):
        client = await _read_until_stopped(monkeypatch, RedisTimeoutError("Timeout reading from redis:6379"))
    assert client.reads == 2
    [record] = [r for r in caplog.records if r.name == redis_bus.__name__]
    assert record.levelno == logging.WARNING
    assert record.exc_info is None and "Traceback" not in caplog.text
    assert record.getMessage() == "Reading Redis streams timed out (Timeout reading from redis:6379) — retrying"


async def test_any_other_read_error_keeps_its_traceback(monkeypatch, caplog):
    with caplog.at_level(logging.DEBUG, logger=redis_bus.__name__):
        client = await _read_until_stopped(monkeypatch, ResponseError("NOGROUP No such key"))
    assert client.reads == 2
    [record] = [r for r in caplog.records if r.name == redis_bus.__name__]
    assert record.levelno == logging.WARNING
    assert record.getMessage() == "Error reading Redis streams — retrying"
    assert record.exc_info is not None and record.exc_info[0] is ResponseError
