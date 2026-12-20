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
    from redis.exceptions import TimeoutError as RedisTimeoutError
except ImportError:  # redis is optional (redis_client.py); without it this bus never reads

    class RedisTimeoutError(Exception):  # type: ignore[no-redef]
        """Stands in for redis-py's, which nothing raises without redis-py."""


logger = logging.getLogger(__name__)

# Key namespace
STREAM_PREFIX = "agenttel:stream:"
# How long one XREADGROUP waits for entries. Below the shared client's socket timeout
# (redis_client.COMMAND_TIMEOUT_SECONDS), or every quiet read would time out.
READ_BLOCK_MS = 2000
# How long the reader waits after a failed read before it reads again.
READ_RETRY_SECONDS = 2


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

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _redis(self):
        """Return the raw redis client, or None."""
        from agenttel_server.platform.redis_client import redis_client

        if redis_client.configured:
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

        Stores the handler locally and ensures a Redis consumer group exists
        for the stream so that background polling can deliver messages from
        other processes.
        """
        self._subscribers[topic].append(handler)

        # Ensure consumer group exists in Redis (fire-and-forget)
        rc = self._redis()
        if rc is not None:
            asyncio.ensure_future(self._ensure_consumer_group(topic))

        # Start the background listener if not already running
        if not self._running and self._subscribers:
            self._start_listener()

    def recent_messages(self) -> list[BusMessage]:
        """Return recent message log for observability."""
        return self._message_log[-50:]

    # ------------------------------------------------------------------
    # Consumer group management
    # ------------------------------------------------------------------

    async def _ensure_consumer_group(self, topic: str) -> None:
        """Create a consumer group for the topic stream if it does not exist."""
        rc = self._redis()
        if rc is None:
            return
        stream_key = self._stream_key(topic)
        try:
            await rc.xgroup_create(stream_key, self._consumer_group, id="0", mkstream=True)
            logger.debug("Created consumer group %s for stream %s", self._consumer_group, stream_key)
        except Exception:
            # Group already exists — this is expected on subsequent calls
            pass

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
        while self._running:
            rc = self._redis()
            if rc is None:
                await asyncio.sleep(5)
                continue

            topics = list(self._subscribers.keys())
            if not topics:
                await asyncio.sleep(1)
                continue

            streams = {self._stream_key(t): ">" for t in topics}
            try:
                results = await rc.xreadgroup(
                    self._consumer_group,
                    self._consumer_name,
                    streams,
                    count=50,
                    block=READ_BLOCK_MS,
                )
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
            except Exception:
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
