"""The bus's reader against a real Redis: what reaches the handlers when Redis loses a stream's group.

    the stream is deleted (FLUSHALL, a lost volume, an eviction)  ─┐
    the group is destroyed and the stream kept                     ├─▶ one warning, every group created
                                                                   ┘   again, and the next event arrives

Each test has a RedisClient of its own, with a name of its own, and streams under a prefix of its own,
removed after it.
"""

from __future__ import annotations

import asyncio
import logging
import uuid

import pytest
import redis.asyncio as aioredis

from agenttel_server.config import settings
from agenttel_server.platform import redis_client as redis_client_module
from agenttel_server.platform.bus import redis_bus
from agenttel_server.platform.bus.redis_bus import RedisBus
from agenttel_server.platform.redis_client import RedisClient

pytestmark = pytest.mark.timeout(30)

_TOPICS = "test-delivery-"


@pytest.fixture
async def admin():
    """A plain client of the test Redis: it reads what reached the server and breaks the streams."""
    client = aioredis.from_url(settings.redis_url, decode_responses=True)
    yield client
    async for key in client.scan_iter(match=f"{redis_bus.STREAM_PREFIX}{_TOPICS}*"):
        await client.delete(key)
    await client.aclose()


@pytest.fixture
def name() -> str:
    """What CLIENT LIST calls this test's connections."""
    return f"agenttel-test-{uuid.uuid4().hex[:12]}"


@pytest.fixture
async def ours(name, monkeypatch):
    """A RedisClient of this test's own, as the shared one the bus reads."""
    rc = RedisClient()
    await rc.initialize(settings.redis_url, client_name=name)
    monkeypatch.setattr(redis_client_module, "redis_client", rc)
    yield rc
    await rc.close()


@pytest.fixture
def topic() -> str:
    return f"{_TOPICS}{uuid.uuid4().hex}"


async def blocked_read(admin, name: str) -> None:
    """Wait until our reader's XREADGROUP is blocked on the server."""
    for _ in range(250):
        for entry in await admin.client_list(_type="normal"):
            if entry.get("name") == name and entry.get("cmd") == "xreadgroup" and "b" in entry.get("flags", ""):
                return
        await asyncio.sleep(0.02)
    raise AssertionError("no XREADGROUP of ours is blocked on the server")


def lost_group_warnings(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == redis_bus.__name__ and "lost its consumer group" in r.getMessage()]


async def next_payload(received: asyncio.Queue, want: dict, timeout: float = 5) -> list[dict]:
    """Every payload handled until ``want`` (included)."""
    seen: list[dict] = []
    while not seen or seen[-1] != want:
        seen.append(await asyncio.wait_for(received.get(), timeout))
    return seen


@pytest.mark.parametrize("loss", ["the stream is deleted", "the group is destroyed"])
async def test_the_next_event_arrives_after_redis_loses_the_group(ours, admin, name, topic, loss, caplog):
    stream = redis_bus.STREAM_PREFIX + topic
    publisher, reader = RedisBus(), RedisBus()
    received: asyncio.Queue[dict] = asyncio.Queue()
    reader.subscribe(topic, lambda message: received.put_nowait(message.payload))
    try:
        with caplog.at_level(logging.WARNING, logger=redis_bus.__name__):
            await blocked_read(admin, name)  # the reader made the group itself, before it read
            assert [g["name"] for g in await admin.xinfo_groups(stream)] == [reader._consumer_group]
            await publisher.publish(topic, {"n": 1}, sender="a")
            assert await next_payload(received, {"n": 1}) == [{"n": 1}]
            await blocked_read(admin, name)

            if loss == "the stream is deleted":
                await admin.delete(stream)
            else:
                await admin.xgroup_destroy(stream, reader._consumer_group)
            await publisher.publish(topic, {"n": 2}, sender="a")
            await next_payload(received, {"n": 2})
            assert [g["name"] for g in await admin.xinfo_groups(stream)] == [reader._consumer_group]
    finally:
        await reader.stop()
    [warning] = lost_group_warnings(caplog)
    # Redis 7.2 and later wake a read blocked on a stream that goes with NOGROUP (older ones: UNBLOCKED).
    assert warning.getMessage().startswith("A Redis stream lost its consumer group (NOGROUP "), warning.getMessage()
    assert "Error reading Redis streams" not in caplog.text


async def test_a_topic_subscribed_later_gets_its_group_before_it_is_read(ours, admin, name, topic):
    later = topic + "-later"
    publisher, reader = RedisBus(), RedisBus()
    received: asyncio.Queue[dict] = asyncio.Queue()
    reader.subscribe(topic, lambda message: None)
    try:
        await blocked_read(admin, name)
        reader.subscribe(later, lambda message: received.put_nowait(message.payload))
        await publisher.publish(later, {"n": 1}, sender="a")
        assert await next_payload(received, {"n": 1}) == [{"n": 1}]
    finally:
        await reader.stop()
