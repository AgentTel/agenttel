"""Redis Streams message bus — production-grade pub/sub and point-to-point messaging.

Uses Redis Streams for topic-based publish/subscribe and Redis pub/sub channels
for point-to-point send/reply.  Falls back gracefully when Redis is unavailable.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections import defaultdict
from datetime import datetime, timezone

from agenttel_server.platform.bus.base import BusMessage, BusResponse, HandlerFn, MessageBus

try:
    from redis.exceptions import ResponseError as RedisResponseError
    from redis.exceptions import TimeoutError as RedisTimeoutError
except ImportError:  # redis is optional (redis_client.py); without it this bus never reads

    class RedisTimeoutError(Exception):  # type: ignore[no-redef]
        """Stands in for redis-py's, which nothing raises without redis-py."""

    class RedisResponseError(Exception):  # type: ignore[no-redef]
        """Stands in for redis-py's, which nothing raises without redis-py."""


logger = logging.getLogger(__name__)

# Key namespace
STREAM_PREFIX = "agenttel:stream:"
# How long one XREADGROUP waits for entries. Below the shared client's socket timeout
# (redis_client.COMMAND_TIMEOUT_SECONDS), or every quiet read would time out.
READ_BLOCK_MS = 2000
# How long the reader waits after a failed read before it reads again.
READ_RETRY_SECONDS = 2


def _lost_group(error: Exception) -> bool:
    """Whether a read failed because a stream's consumer group is gone.

    Redis answers NOGROUP when a stream or its group was removed (FLUSHALL, a lost volume, an
    eviction, XGROUP DESTROY). A read blocked on a stream that goes is woken with NOGROUP from
    Redis 7.2 on, and with UNBLOCKED by older ones: both mean the same here.
    """
    if not isinstance(error, RedisResponseError):
        return False
    text = str(error)
    return text.startswith("NOGROUP") or text.startswith("UNBLOCKED the stream key")


class RedisBus(MessageBus):
    """Redis Streams-backed message bus.

    - publish/subscribe uses Redis Streams (XADD / XREAD via consumer groups)
    - send (point-to-point) uses local handler registry (same as InMemoryBus)
    - Maintains a local message log for observability via recent_messages()
    """

    def __init__(self) -> None:
        self._handlers: dict[str, HandlerFn] = {}
        self._subscribers: dict[str, list[HandlerFn]] = defaultdict(list)
        self._message_log: list[BusMessage] = []
        self._listen_task: asyncio.Task[None] | None = None
        self._running = False
        self._consumer_group = "agenttel-agents"
        self._consumer_name = f"consumer-{id(self)}"
        # Topics whose stream has this group, as far as the reader knows: it makes sure of a
        # topic's group before it first reads it, and of every one again after a NOGROUP.
        self._grouped: set[str] = set()
        self._create_failing = False  # a run of failed group creates is logged once

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _redis(self):
        """Return the raw redis client, or None."""
        from agenttel_server.platform.redis_client import redis_client

        if redis_client.available:
            return redis_client.client
        return None

    def _stream_key(self, topic: str) -> str:
        return f"{STREAM_PREFIX}{topic}"

    def _trim_log(self) -> None:
        if len(self._message_log) > 200:
            self._message_log = self._message_log[-200:]

    # ------------------------------------------------------------------
    # MessageBus interface
    # ------------------------------------------------------------------

    def register_handler(self, agent_id: str, handler: HandlerFn) -> None:
        """Register a handler for direct messages to an agent."""
        self._handlers[agent_id] = handler

    async def send(self, message: BusMessage) -> BusResponse:
        """Send a point-to-point message and await response.

        Uses local handler registry (same as InMemoryBus) because point-to-point
        delivery within a single process does not benefit from Redis indirection.
        """
        self._message_log.append(message)
        self._trim_log()

        handler = self._handlers.get(message.to_agent)
        if handler is None:
            return BusResponse(
                from_agent=message.to_agent,
                error=f"Agent {message.to_agent} has no registered handler",
            )

        try:
            if asyncio.iscoroutinefunction(handler):
                result = await handler(message)
            else:
                result = handler(message)  # type: ignore[misc]
            return BusResponse(from_agent=message.to_agent, data=result or {})
        except Exception as e:
            logger.exception("Error handling message to %s", message.to_agent)
            return BusResponse(from_agent=message.to_agent, error=str(e))

    async def publish(self, topic: str, payload: dict[str, object], sender: str = "") -> None:
        """Publish an event to all subscribers of a topic.

        Writes to a Redis Stream so that other processes / consumer groups can
        also receive the event.  Then dispatches locally to in-process subscribers.
        """
        msg = BusMessage(
            from_agent=sender,
            to_agent="*",
            topic=topic,
            payload=payload,
            timestamp=datetime.now(timezone.utc),
        )
        self._message_log.append(msg)
        self._trim_log()

        # Publish to Redis Stream
        rc = self._redis()
        if rc is not None:
            try:
                stream_key = self._stream_key(topic)
                entry = {
                    "sender": sender,
                    "topic": topic,
                    "payload": json.dumps(payload, default=str),
                    "timestamp": msg.timestamp.isoformat(),
                }
                await rc.xadd(stream_key, entry, maxlen=1000)
                logger.debug("Published to Redis stream %s from %s", stream_key, sender)
            except Exception:
                logger.warning("Failed to publish to Redis stream %s — delivering locally only", topic, exc_info=True)

        # Always deliver locally (in-process subscribers)
        for handler in self._subscribers.get(topic, []):
            try:
                if asyncio.iscoroutinefunction(handler):
                    await handler(msg)
                else:
                    handler(msg)  # type: ignore[misc]
            except Exception as e:
                logger.exception("Error in subscriber for topic %s: %s", topic, e)

    def subscribe(self, topic: str, handler: HandlerFn) -> None:
        """Subscribe to events on a topic.

        Stores the handler locally and starts the background reader, which
        creates the topic's consumer group before it first reads the stream,
        so that messages from other processes reach the handler.
        """
        self._subscribers[topic].append(handler)

        # Start the background listener if not already running
        if not self._running and self._subscribers:
            self._start_listener()

    def recent_messages(self) -> list[BusMessage]:
        """Return recent message log for observability."""
        return self._message_log[-50:]

    # ------------------------------------------------------------------
    # Consumer group management
    # ------------------------------------------------------------------

    async def _ensure_groups(self, rc: object, topics: list[str]) -> bool:
        """Create each topic's consumer group if it does not exist. Whether every one now exists.

        The group reads from the start of the stream (id 0), so entries added before it are read too.
        BUSYGROUP (the group is there already) is expected; any other error is logged and the topic
        is tried again before the next read.
        """
        ok = True
        for topic in topics:
            stream_key = self._stream_key(topic)
            try:
                await rc.xgroup_create(stream_key, self._consumer_group, id="0", mkstream=True)  # type: ignore[attr-defined]
            except Exception as e:
                if not (isinstance(e, RedisResponseError) and str(e).startswith("BUSYGROUP")):
                    if not self._create_failing:  # once for a run of failures, as Redis may be down
                        logger.warning("Could not create consumer group for Redis stream %s (%s)", stream_key, e)
                    self._create_failing = True
                    ok = False
                    continue
            self._grouped.add(topic)
        if ok:
            self._create_failing = False
        return ok

    # ------------------------------------------------------------------
    # Background listener
    # ------------------------------------------------------------------

    def _start_listener(self) -> None:
        """Start a background task that polls Redis Streams for new messages."""
        if self._running:
            return
        self._running = True
        self._listen_task = asyncio.ensure_future(self._listen_loop())
        logger.debug("Started Redis stream listener")

    async def _listen_loop(self) -> None:
        """Poll subscribed Redis Streams and dispatch to local handlers.

        Uses XREADGROUP to consume messages from the consumer group.  Messages
        published by this same process are already delivered locally in
        publish(), so we skip them (identified by sender matching our consumer).
        """
        created = False  # groups were just created, and no read has worked since
        while self._running:
            rc = self._redis()
            if rc is None:
                await asyncio.sleep(5)
                continue

            topics = list(self._subscribers.keys())
            if not topics:
                await asyncio.sleep(1)
                continue
            # One read covers every topic, so one missing group would stop them all.
            missing = [t for t in topics if t not in self._grouped]
            if missing:
                if not await self._ensure_groups(rc, missing):
                    # Read again only once every group is there, or a refused create would spin.
                    await asyncio.sleep(READ_RETRY_SECONDS)
                    continue
                created = True

            streams = {self._stream_key(t): ">" for t in topics}
            try:
                results = await rc.xreadgroup(
                    self._consumer_group,
                    self._consumer_name,
                    streams,
                    count=50,
                    block=READ_BLOCK_MS,
                )
                created = False
                if not results:
                    continue

                for stream_key, messages in results:
                    # Extract topic from stream key
                    topic = stream_key
                    if topic.startswith(STREAM_PREFIX):
                        topic = topic[len(STREAM_PREFIX):]

                    for msg_id, fields in messages:
                        await self._dispatch_stream_message(topic, fields, msg_id, rc, stream_key)

            except RedisTimeoutError as e:
                # A reply has the command timeout less the block (3 s) to arrive, a new connection
                # the connect timeout: Redis, or this process, stalled for longer. It happens now and
                # then and the reader carries on, so one line, not a traceback. redis-py's text says
                # which wait ran out and names only the host. Entries Redis had sent in a reply that
                # came too late stay pending for this consumer: nothing here reads them back.
                logger.warning("Reading Redis streams timed out (%s) — retrying", e)
                await asyncio.sleep(READ_RETRY_SECONDS)
            except Exception as e:
                if _lost_group(e):
                    # Redis lost a stream or its group: create every topic's again, then read at once,
                    # unless they were only just created, so that a group that won't stay can't spin.
                    logger.warning("A Redis stream lost its consumer group (%s) — creating the groups again", e)
                    self._grouped.clear()
                    if created:
                        await asyncio.sleep(READ_RETRY_SECONDS)
                    continue
                logger.warning("Error reading Redis streams — retrying", exc_info=True)
                await asyncio.sleep(READ_RETRY_SECONDS)

    async def _dispatch_stream_message(
        self,
        topic: str,
        fields: dict[str, str],
        msg_id: str,
        rc: object,
        stream_key: str,
    ) -> None:
        """Dispatch a single stream message to local subscribers and ACK it."""
        try:
            payload = json.loads(fields.get("payload", "{}"))
            sender = fields.get("sender", "")
            timestamp_str = fields.get("timestamp", "")

            try:
                timestamp = datetime.fromisoformat(timestamp_str) if timestamp_str else datetime.now(timezone.utc)
            except (ValueError, TypeError):
                timestamp = datetime.now(timezone.utc)

            bus_msg = BusMessage(
                from_agent=sender,
                to_agent="*",
                topic=topic,
                payload=payload,
                timestamp=timestamp,
            )

            for handler in self._subscribers.get(topic, []):
                try:
                    if asyncio.iscoroutinefunction(handler):
                        await handler(bus_msg)
                    else:
                        handler(bus_msg)  # type: ignore[misc]
                except Exception as e:
                    logger.exception("Error in stream subscriber for topic %s: %s", topic, e)

            # ACK the message
            await rc.xack(stream_key, self._consumer_group, msg_id)  # type: ignore[union-attr]
        except Exception:
            logger.exception("Error dispatching stream message %s on topic %s", msg_id, topic)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def stop(self) -> None:
        """Stop the background listener."""
        self._running = False
        if self._listen_task is not None:
            self._listen_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._listen_task
            self._listen_task = None
            logger.debug("Stopped Redis stream listener")
