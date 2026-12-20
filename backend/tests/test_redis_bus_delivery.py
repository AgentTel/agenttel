"""The bus's reader against a real Redis: every entry that reached Redis is handled, at least once.

    the stream is deleted (FLUSHALL, a lost volume, an eviction)  ─┐
    the group is destroyed and the stream kept                     ├─▶ one warning, every group created
                                                                   ┘   again, and the next event arrives
    an entry read and never acknowledged (a worker stopped, a reply or an XACK lost)
        ──▶ taken over once idle, and handled; one already handled is acknowledged, not run again
    an entry that can't be decoded, or an event too old for the agents ──▶ acknowledged, not delivered
    a restart ──▶ a consumer of its own; consumers with nothing pending, long idle, are removed

Each test has a RedisClient of its own, with a name of its own, and streams under a prefix of its own,
removed after it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import redis.asyncio as aioredis
from redis.exceptions import ConnectionError as RedisConnectionError

from agenttel_server.config import settings
from agenttel_server.models.events import AgentEvent, EventType
from agenttel_server.platform import redis_client as redis_client_module
from agenttel_server.platform.bus import redis_bus
from agenttel_server.platform.bus.redis_bus import RedisBus
from agenttel_server.platform.redis_client import RedisClient
from agenttel_server.platform.telemetry.ingest_events import INGEST_EVENTS_TOPIC, IngestEvents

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
            # A group created again reads from the start: the event already handled isn't run again.
            assert await next_payload(received, {"n": 2}) == [{"n": 2}]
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


# --- entries never acknowledged ---------------------------------------------------------------------


@pytest.fixture
def quick(monkeypatch):
    """Entries are taken over once idle 0.3 s, checked every 0.1 s."""
    monkeypatch.setattr(redis_bus, "CLAIM_MIN_IDLE_MS", 300, raising=False)
    monkeypatch.setattr(redis_bus, "CLAIM_EVERY_SECONDS", 0.1, raising=False)


async def pending(admin, stream: str, group: str = "agenttel-agents") -> int:
    return (await admin.xpending(stream, group))["pending"]


async def until(check, timeout: float = 5) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not await check():
        assert asyncio.get_running_loop().time() < deadline, "not in time"
        await asyncio.sleep(0.05)


async def add(admin, topic: str, payload: dict | str, timestamp: str = "") -> str:
    """An entry as publish() writes it (``payload`` as given when it's a string)."""
    return await admin.xadd(redis_bus.STREAM_PREFIX + topic, {
        "sender": "a", "topic": topic, "payload": payload if isinstance(payload, str) else json.dumps(payload),
        "timestamp": timestamp or datetime.now(timezone.utc).isoformat(),
    })


async def test_entries_another_consumer_read_and_never_acknowledged_are_handled(ours, admin, topic, quick):
    stream = redis_bus.STREAM_PREFIX + topic
    await admin.xgroup_create(stream, "agenttel-agents", id="0", mkstream=True)
    for n in (1, 2, 3):
        await add(admin, topic, {"n": n})
    [[_, read]] = await admin.xreadgroup("agenttel-agents", "a-worker-that-stopped", {stream: ">"}, count=10)
    assert len(read) == 3 and await pending(admin, stream) == 3

    reader = RedisBus()
    received: asyncio.Queue[dict] = asyncio.Queue()
    reader.subscribe(topic, lambda message: received.put_nowait(message.payload))
    try:
        assert await next_payload(received, {"n": 3}) == [{"n": 1}, {"n": 2}, {"n": 3}]
        await until(lambda: _is(pending(admin, stream), 0))
    finally:
        await reader.stop()


async def _is(value, expected) -> bool:
    return await value == expected


async def test_a_reader_stopped_on_its_first_entry_leaves_all_three_to_the_next(ours, admin, topic, quick):
    stream = redis_bus.STREAM_PREFIX + topic
    started, never = asyncio.Event(), asyncio.Event()

    async def stuck(message) -> None:
        started.set()
        await never.wait()

    for n in (1, 2, 3):  # before the reader's group, made at the stream's start: one batch of three
        await add(admin, topic, {"n": n})
    first = RedisBus()
    first.subscribe(topic, stuck)
    await asyncio.wait_for(started.wait(), 5)
    began = asyncio.get_running_loop().time()
    await first.stop()
    # Its handler had STOP_GRACE_SECONDS, then was cancelled: nothing acknowledged.
    assert 1.8 < asyncio.get_running_loop().time() - began < 3
    assert await pending(admin, stream) == 3

    second = RedisBus()
    received: asyncio.Queue[dict] = asyncio.Queue()
    second.subscribe(topic, lambda message: received.put_nowait(message.payload))
    try:
        assert await next_payload(received, {"n": 3}) == [{"n": 1}, {"n": 2}, {"n": 3}]
        await until(lambda: _is(pending(admin, stream), 0))
    finally:
        await second.stop()


async def test_a_handler_that_ends_within_the_grace_after_stop_is_acknowledged(ours, admin, topic):
    stream = redis_bus.STREAM_PREFIX + topic
    started, ended = asyncio.Event(), asyncio.Event()

    async def slow(message) -> None:
        started.set()
        await asyncio.sleep(0.5)
        ended.set()

    await add(admin, topic, {"n": 1})  # one batch of two, as above
    await add(admin, topic, {"n": 2})
    reader = RedisBus()
    reader.subscribe(topic, slow)
    await asyncio.wait_for(started.wait(), 5)
    await reader.stop()
    assert ended.is_set()
    # The first entry acknowledged; the second, never started, left pending for another reader.
    assert await pending(admin, stream) == 1


async def test_an_idle_reader_stops_at_once(ours, admin, name, topic):
    reader = RedisBus()
    reader.subscribe(topic, lambda message: None)
    await blocked_read(admin, name)
    began = asyncio.get_running_loop().time()
    await reader.stop()
    assert asyncio.get_running_loop().time() - began < 0.5


async def test_an_xack_that_fails_once_runs_the_handler_once_and_leaves_nothing_pending(
        ours, admin, topic, quick, monkeypatch, caplog):
    stream = redis_bus.STREAM_PREFIX + topic
    xack, failed = ours.client.xack, []

    async def fails_once(*args):
        if not failed:
            failed.append(args)
            raise RedisConnectionError("Connection closed by server.")
        return await xack(*args)

    monkeypatch.setattr(ours.client, "xack", fails_once)
    handled: list[dict] = []
    reader = RedisBus()
    reader.subscribe(topic, lambda message: handled.append(message.payload))
    try:
        with caplog.at_level(logging.WARNING, logger=redis_bus.__name__):
            await add(admin, topic, {"n": 1})
            await until(lambda: _is(pending(admin, stream), 0) if failed else _false())
            await asyncio.sleep(0.5)  # more claim passes: none runs it again
    finally:
        await reader.stop()
    assert handled == [{"n": 1}]
    assert "Could not acknowledge entry" in caplog.text


async def _false() -> bool:
    return False


async def test_a_handler_that_raises_runs_once(ours, admin, topic, quick):
    stream = redis_bus.STREAM_PREFIX + topic
    calls: list[dict] = []

    def raises(message) -> None:
        calls.append(message.payload)
        raise RuntimeError("a handler's bug")

    reader = RedisBus()
    reader.subscribe(topic, raises)
    try:
        await add(admin, topic, {"n": 1})
        await until(lambda: _is(pending(admin, stream), 0) if calls else _false())
        await asyncio.sleep(0.5)
    finally:
        await reader.stop()
    assert calls == [{"n": 1}]


async def test_an_entry_that_cant_be_decoded_is_acknowledged(ours, admin, topic, quick, caplog):
    stream = redis_bus.STREAM_PREFIX + topic
    reader = RedisBus()
    received: asyncio.Queue[dict] = asyncio.Queue()
    reader.subscribe(topic, lambda message: received.put_nowait(message.payload))
    try:
        with caplog.at_level(logging.WARNING, logger=redis_bus.__name__):
            bad = await add(admin, topic, "{not json")
            await add(admin, topic, {"n": 1})
            assert await next_payload(received, {"n": 1}) == [{"n": 1}]
            await until(lambda: _is(pending(admin, stream), 0))
    finally:
        await reader.stop()
    assert f"Skipped entry {bad} on Redis stream {stream} that can't be decoded" in caplog.text


async def test_an_event_over_five_minutes_old_is_acknowledged_and_not_delivered(ours, admin, name, quick):
    stream = redis_bus.STREAM_PREFIX + INGEST_EVENTS_TOPIC
    delivered: list[AgentEvent] = []

    async def sink(event: AgentEvent) -> None:
        delivered.append(event)

    def event(at: datetime, version: str) -> dict:
        return {"event_type": EventType.DEPLOY_DETECTED.value, "source_agent": "ingestion-pipeline",
                "data": {"service": "checkout", "version": version}, "timestamp": at.isoformat(),
                "correlation_id": "", "tenant_id": "a-tenant"}

    now = datetime.now(timezone.utc)
    await admin.delete(stream)  # the topic's stream is shared: start it empty
    reader = RedisBus()
    IngestEvents().forward_from(reader, sink)
    try:
        await blocked_read(admin, name)
        await add(admin, INGEST_EVENTS_TOPIC, event(now - timedelta(minutes=6), "old"))
        await add(admin, INGEST_EVENTS_TOPIC, event(now, "new"))
        await until(lambda: _is(pending(admin, stream), 0) if delivered else _false())
    finally:
        await reader.stop()
        await admin.delete(stream)
    assert [e.data["version"] for e in delivered] == ["new"]


async def test_a_slow_batch_runs_each_entry_once(ours, admin, name, topic, monkeypatch):
    # Each entry takes 0.15 s, so the last of five has been idle 0.6 s, past the 0.2 s claim limit,
    # before its turn: a claim while the batch runs would take it over and run it again.
    monkeypatch.setattr(redis_bus, "CLAIM_MIN_IDLE_MS", 200, raising=False)
    monkeypatch.setattr(redis_bus, "CLAIM_EVERY_SECONDS", 0.05, raising=False)
    stream = redis_bus.STREAM_PREFIX + topic
    handled: list[int] = []

    async def slow(message) -> None:
        await asyncio.sleep(0.15)
        handled.append(message.payload["n"])

    reader = RedisBus()
    reader.subscribe(topic, slow)
    try:
        await blocked_read(admin, name)
        await admin.xadd(stream, {"payload": json.dumps({"n": 0})})  # a batch of one, to start the reader's clock
        for n in range(1, 6):
            await add(admin, topic, {"n": n})
        await until(lambda: _is(pending(admin, stream), 0) if len(handled) >= 6 else _false(), timeout=10)
        await asyncio.sleep(0.5)
    finally:
        await reader.stop()
    assert sorted(handled) == [0, 1, 2, 3, 4, 5]


async def test_after_five_restarts_one_consumer_is_left(ours, admin, name, topic, quick, monkeypatch):
    stream = redis_bus.STREAM_PREFIX + topic
    names = []
    for n in range(5):
        reader = RedisBus()
        received: asyncio.Queue[dict] = asyncio.Queue()
        reader.subscribe(topic, lambda message, q=received: q.put_nowait(message.payload))
        await blocked_read(admin, name)
        await add(admin, topic, {"n": n})
        await next_payload(received, {"n": n})
        await reader.stop()
        names.append(reader._consumer_name)
    assert len(set(names)) == 5
    assert sorted(c["name"] for c in await admin.xinfo_consumers(stream, "agenttel-agents")) == sorted(names)
    # One more, with an entry pending: it is never removed, however long idle.
    await add(admin, topic, {"n": 5})
    await admin.xreadgroup("agenttel-agents", "holds-one", {stream: ">"}, count=1)
    monkeypatch.setattr(redis_bus, "CLAIM_MIN_IDLE_MS", 3_600_000, raising=False)  # so nothing takes its entry over
    monkeypatch.setattr(redis_bus, "CONSUMER_MAX_IDLE_MS", 400, raising=False)
    await asyncio.sleep(0.5)

    last = RedisBus()
    last.subscribe(topic, lambda message: None)
    try:
        async def one_left() -> bool:
            left = sorted(c["name"] for c in await admin.xinfo_consumers(stream, "agenttel-agents"))
            return left == sorted(["holds-one", last._consumer_name])
        await until(one_left)
    finally:
        await last.stop()
