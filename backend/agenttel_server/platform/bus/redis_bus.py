"""Redis Streams message bus — production-grade pub/sub and point-to-point messaging.

Uses Redis Streams for topic-based publish/subscribe and Redis pub/sub channels
for point-to-point send/reply.  Falls back gracefully when Redis is unavailable.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import secrets
import socket
from collections import OrderedDict, defaultdict
from datetime import datetime, timezone

from agenttel_server.platform.bus.base import BusMessage, BusResponse, HandlerFn, MessageBus
from agenttel_server.platform.gate_scope import OutsideTheGateError, agent_code, gate_closed

try:
    from redis.exceptions import ConnectionError as RedisConnectionError
    from redis.exceptions import ResponseError as RedisResponseError
    from redis.exceptions import TimeoutError as RedisTimeoutError
except ImportError:  # redis is optional (redis_client.py); without it this bus never reads

    class RedisConnectionError(Exception):  # type: ignore[no-redef]
        """Stands in for redis-py's, which nothing raises without redis-py."""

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
# Entries read but never acknowledged (a worker that stopped, a reply or an XACK lost) are taken
# over with XAUTOCLAIM once idle this long, checked this often, this many at a time.
CLAIM_MIN_IDLE_MS = 60_000
CLAIM_EVERY_SECONDS = 30
CLAIM_COUNT = 50
# A consumer with nothing pending and idle this long is removed from the group: each process
# reads under a name of its own, so every restart leaves one behind.
CONSUMER_MAX_IDLE_MS = 3_600_000
# How many handled entry ids the reader remembers per stream, to acknowledge one it is given
# again without running its handlers twice. The stream keeps 1,000 entries.
SEEN_PER_STREAM = 2_000
# How long stop() lets a running handler finish and acknowledge its entry before cancelling it.
STOP_GRACE_SECONDS = 2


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


def _consumer_name() -> str:
    """A name no other process, or later run of this one, reads under: host, pid and a random part."""
    return f"{socket.gethostname()}-{os.getpid()}-{secrets.token_hex(4)}"


class RedisBus(MessageBus):
    """Redis Streams-backed message bus.

    - publish/subscribe uses Redis Streams (XADD / XREAD via consumer groups)
    - send (point-to-point) uses local handler registry (same as InMemoryBus)
    - Maintains a local message log for observability via recent_messages()

    Delivery from a stream is at least once. An entry is acknowledged after its handlers ran,
    whether or not one raised (a handler that raises is logged, not run again). An entry that was
    read and never acknowledged, because its worker stopped or a reply or an XACK was lost, is
    taken over by a reader once it has been idle CLAIM_MIN_IDLE_MS and handled again. The reader
    remembers the last SEEN_PER_STREAM entry ids it handled on each stream and acknowledges one
    it is given again without running it: that covers a lost XACK, and a group created again from
    the start of its stream for the entries this process handled. It can't cover a worker that stops between a handler and its XACK,
    or another reader taking over the entries of a batch this one is still slowly working
    through, so handlers should tolerate an event they have already seen.
    """

    def __init__(self) -> None:
        self._handlers: dict[str, HandlerFn] = {}
        self._subscribers: dict[str, list[HandlerFn]] = defaultdict(list)
        self._message_log: list[BusMessage] = []
        self._listen_task: asyncio.Task[None] | None = None
        self._running = False
        self._consumer_group = "agenttel-agents"
        self._consumer_name = _consumer_name()
        # Topics whose stream has this group, as far as the reader knows: it makes sure of a
        # topic's group before it first reads it, and of every one again after a NOGROUP.
        self._grouped: set[str] = set()
        # What has been logged, each once, since a read last worked: failed reads, and the failed
        # group creates that keep the reader from reading.
        self._read_failures: set[str] = set()
        self._seen: dict[str, OrderedDict[str, None]] = {}
        self._next_claim = 0.0  # loop time of the next XAUTOCLAIM pass: the first read's
        self._claim_failing = False  # a run of failed claim passes is logged once
        self._dispatching = False  # handlers of an entry are running: stop() gives them time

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
            with gate_closed(), agent_code(message.to_agent):  # the receiving agent's own code
                if asyncio.iscoroutinefunction(handler):
                    result = await handler(message)
                else:
                    result = handler(message)  # type: ignore[misc]
            return BusResponse(from_agent=message.to_agent, data=result or {})
        except OutsideTheGateError:
            raise  # a bug, never swallowed: raised only outside production (platform/gate_scope.py)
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
                with gate_closed():  # a subscriber runs nothing through the publisher's gate
                    if asyncio.iscoroutinefunction(handler):
                        await handler(msg)
                    else:
                        handler(msg)  # type: ignore[misc]
            except OutsideTheGateError:
                raise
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
                    if self._new_read_failure(e):
                        logger.warning("Could not create consumer group for Redis stream %s (%s)", stream_key, e)
                    ok = False
                    continue
            self._grouped.add(topic)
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

        Uses XREADGROUP to consume messages from the consumer group, and every
        CLAIM_EVERY_SECONDS takes over entries left unacknowledged (see the
        class docstring). publish() also delivers to this process's own
        subscribers, so a process that published to a topic it reads would
        handle its own message twice; none does.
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

            # Here, between batches, not in a task of its own: entries late in a slow batch grow
            # idle while the batch runs, and a second task would take them over and run them twice.
            if asyncio.get_running_loop().time() >= self._next_claim:
                self._next_claim = asyncio.get_running_loop().time() + CLAIM_EVERY_SECONDS
                if await self._claim_idle(rc, topics):
                    self._grouped.clear()
                    continue
                if not self._running:
                    break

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
                if self._read_failures:
                    logger.info("Reading Redis streams works again")
                    self._read_failures.clear()
                if not results:
                    continue

                for stream_key, messages in results:
                    # Extract topic from stream key
                    topic = stream_key
                    if topic.startswith(STREAM_PREFIX):
                        topic = topic[len(STREAM_PREFIX):]

                    for msg_id, fields in messages:
                        if not self._running:
                            break  # stopping: the rest stay pending, for a reader to take over
                        await self._dispatch(topic, fields, msg_id, rc, stream_key)

            except RedisTimeoutError as e:
                # A reply has the command timeout less the block (3 s) to arrive, a new connection
                # the connect timeout: Redis, or this process, stalled for longer. It happens now and
                # then and the reader carries on, so one line, not a traceback. redis-py's text says
                # which wait ran out and names only the host. Entries Redis had sent in a reply that
                # came too late stay pending for this consumer, and a claim pass takes them over
                # once they have been idle CLAIM_MIN_IDLE_MS.
                if self._new_read_failure(e):
                    logger.warning("Reading Redis streams timed out (%s) — retrying", e)
                await asyncio.sleep(READ_RETRY_SECONDS)
            except RedisConnectionError as e:
                # Redis is down, still loading, or refuses this client's login: redis-py's text says which.
                if self._new_read_failure(e):
                    logger.warning("Error reading Redis streams (%s) — retrying", e)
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
                if self._new_read_failure(e):
                    logger.warning("Error reading Redis streams — retrying", exc_info=True)
                await asyncio.sleep(READ_RETRY_SECONDS)

    def _new_read_failure(self, error: Exception) -> bool:
        """Whether ``error`` is the first of its kind since a read last worked: the rest aren't logged,
        as Redis may be down for hours and the reader tries every READ_RETRY_SECONDS.

        By type and text: redis-py raises the same ConnectionError for a refused connection, a bad
        certificate and a host name that doesn't resolve, and only the text tells them apart.
        """
        failure = f"{type(error).__name__}: {error}"
        new = failure not in self._read_failures
        self._read_failures.add(failure)
        return new

    async def _dispatch(self, topic: str, fields: dict[str, str] | None, msg_id: str, rc: object,
                        stream_key: str) -> None:
        """Dispatch one entry, telling stop() that handlers are running meanwhile."""
        self._dispatching = True
        try:
            await self._dispatch_stream_message(topic, fields, msg_id, rc, stream_key)
        finally:
            self._dispatching = False

    async def _dispatch_stream_message(
        self,
        topic: str,
        fields: dict[str, str] | None,
        msg_id: str,
        rc: object,
        stream_key: str,
    ) -> None:
        """Dispatch a single stream message to local subscribers and ACK it.

        An entry already handled is acknowledged and not run again. One that can't be decoded is
        acknowledged with a warning, or it would come back with every claim pass.
        """
        seen = self._seen.setdefault(stream_key, OrderedDict())
        if msg_id in seen:
            await self._ack(rc, stream_key, msg_id)
            return
        try:
            payload = json.loads((fields or {}).get("payload", "{}"))
            sender = (fields or {}).get("sender", "")
            timestamp_str = (fields or {}).get("timestamp", "")
            if not isinstance(payload, dict):
                raise TypeError(f"payload is a {type(payload).__name__}, not an object")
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
        except (ValueError, TypeError, AttributeError) as e:  # a pydantic ValidationError is a ValueError
            logger.warning("Skipped entry %s on Redis stream %s that can't be decoded (%s)", msg_id, stream_key, e)
            self._remember(seen, msg_id)
            await self._ack(rc, stream_key, msg_id)
            return

        for handler in self._subscribers.get(topic, []):
            try:
                with gate_closed():
                    if asyncio.iscoroutinefunction(handler):
                        await handler(bus_msg)
                    else:
                        handler(bus_msg)  # type: ignore[misc]
            except OutsideTheGateError:
                raise
            except Exception as e:
                logger.exception("Error in stream subscriber for topic %s: %s", topic, e)

        # Remembered before the XACK, so that one that fails doesn't run the entry again.
        self._remember(seen, msg_id)
        await self._ack(rc, stream_key, msg_id)

    @staticmethod
    def _remember(seen: OrderedDict[str, None], msg_id: str) -> None:
        seen[msg_id] = None
        while len(seen) > SEEN_PER_STREAM:
            seen.popitem(last=False)

    async def _ack(self, rc: object, stream_key: str, msg_id: str) -> None:
        try:
            await rc.xack(stream_key, self._consumer_group, msg_id)  # type: ignore[attr-defined]
        except Exception as e:
            # It stays pending: a claim pass gives it back, and it is acknowledged then, unrun.
            logger.warning("Could not acknowledge entry %s on Redis stream %s (%s)", msg_id, stream_key, e)

    # ------------------------------------------------------------------
    # Entries never acknowledged, and consumers gone
    # ------------------------------------------------------------------

    async def _claim_idle(self, rc: object, topics: list[str]) -> bool:
        """Take over and handle each stream's entries idle CLAIM_MIN_IDLE_MS, then remove consumers
        gone for good. Whether a stream's group was lost (the caller creates the groups again).

        Each stream, and each removal, is tried on its own. A failure never stops the reads, and a
        run of failed passes is logged once.
        """
        claimed = gone = 0
        failure: Exception | None = None
        for topic in topics:
            if not self._running:
                break
            stream_key = self._stream_key(topic)
            try:
                took, trimmed = await self._claim_stream(rc, topic, stream_key)
                claimed, gone = claimed + took, gone + trimmed
            except Exception as e:
                if _lost_group(e):
                    logger.warning("A Redis stream lost its consumer group (%s) — creating the groups again", e)
                    return True
                failure = failure or e
                continue
            try:
                await self._remove_gone_consumers(rc, stream_key)
            except Exception as e:
                failure = failure or e
        if failure is not None:
            if not self._claim_failing:
                logger.warning("Could not take over unacknowledged Redis stream entries (%s) — reading on", failure)
            self._claim_failing = True
        else:
            if self._claim_failing:
                logger.info("Taking over unacknowledged Redis stream entries works again")
            self._claim_failing = False
        if claimed or gone:
            logger.info("Took over %d unacknowledged Redis stream entries (%d more were trimmed)", claimed, gone)
        return False

    async def _claim_stream(self, rc: object, topic: str, stream_key: str) -> tuple[int, int]:
        """XAUTOCLAIM one stream, following its cursor. (entries handled, entries already trimmed)."""
        claimed = gone = 0
        cursor = "0-0"
        while self._running:
            reply = await rc.xautoclaim(  # type: ignore[attr-defined]
                stream_key, self._consumer_group, self._consumer_name,
                min_idle_time=CLAIM_MIN_IDLE_MS, start_id=cursor, count=CLAIM_COUNT,
            )
            cursor, entries = reply[0], reply[1] or []
            # Redis 7 lists the ids of entries trimmed from the stream, and drops them itself.
            gone += len(reply[2]) if len(reply) > 2 and reply[2] else 0
            for msg_id, fields in entries:
                if not self._running:
                    break
                if msg_id is None:
                    # Redis 6.2 answers an entry trimmed from the stream with nil, and keeps it
                    # pending: with no id to acknowledge, it is counted and left.
                    gone += 1
                    continue
                claimed += 1
                if not fields:
                    await self._ack(rc, stream_key, msg_id)  # nothing to run
                    continue
                await self._dispatch(topic, fields, msg_id, rc, stream_key)
            if cursor in ("0-0", b"0-0"):
                break
        return claimed, gone

    async def _remove_gone_consumers(self, rc: object, stream_key: str) -> None:
        """Remove consumers with nothing pending, idle CONSUMER_MAX_IDLE_MS. Never this one, and never
        one with pending entries: removing it would drop them."""
        for consumer in await rc.xinfo_consumers(stream_key, self._consumer_group):  # type: ignore[attr-defined]
            name = consumer.get("name")
            if (name and name != self._consumer_name and int(consumer.get("pending", 1)) == 0
                    and int(consumer.get("idle", 0)) > CONSUMER_MAX_IDLE_MS):
                # Two calls, so a consumer back after an hour away could read entries in between.
                dropped = await rc.xgroup_delconsumer(  # type: ignore[attr-defined]
                    stream_key, self._consumer_group, name,
                )
                if dropped:
                    logger.warning("Removed consumer %s from Redis stream %s with %s pending entries, "
                                   "which no reader will take over", name, stream_key, dropped)
                else:
                    logger.debug("Removed consumer %s from Redis stream %s", name, stream_key)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def stop(self) -> None:
        """Stop the background listener, between entries.

        A handler that is running gets STOP_GRACE_SECONDS to finish and acknowledge its entry
        before it is cancelled; the rest of its batch stays pending, for a reader to take over.
        A read waiting for entries is cancelled at once.
        """
        self._running = False
        task = self._listen_task
        if task is not None:
            if self._dispatching and not task.done():
                await asyncio.wait({task}, timeout=STOP_GRACE_SECONDS)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            self._listen_task = None
            logger.debug("Stopped Redis stream listener")
