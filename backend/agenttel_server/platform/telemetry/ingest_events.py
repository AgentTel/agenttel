"""Agent events raised at ingest reach the agents, wherever they run.

    ingest code (SDK anomaly flags on spans, AgentTel log events)
      │ ingest_events.publish(event)
      ├─ this process runs the agents ──▶ local sink (the coordinator)
      └─ it doesn't (split roles) ─────▶ bus topic "ingest.agent_events" (Redis Streams)
                                           └─▶ the worker's subscriber ──▶ its coordinator

main wires the sink at import (worker roles) and the bus in the lifespan,
by role (platform/roles.py). Platform code can't import the coordinator, so
the sink is passed in.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone

from agenttel_server.models.events import AgentEvent, EventType
from agenttel_server.platform.bus.base import BusMessage, MessageBus
from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.platform.telemetry_store.series import to_utc

logger = logging.getLogger(__name__)

INGEST_EVENTS_TOPIC = "ingest.agent_events"
# The stream keeps up to 1,000 events, and a worker's new consumer group reads
# from the start: older events are history, not something for agents to act on.
MAX_EVENT_AGE = timedelta(minutes=5)

Sink = Callable[[AgentEvent], Awaitable[object]]


def _payload(event: AgentEvent) -> dict[str, object]:
    return {
        "event_type": event.event_type.value,
        "source_agent": event.source_agent,
        "data": event.data,
        "timestamp": event.timestamp.isoformat(),
        "correlation_id": event.correlation_id,
        "tenant_id": event.tenant_id,
    }


def _event(payload: dict) -> AgentEvent:
    """The event a payload carries. Raises KeyError or ValueError for a malformed one."""
    try:
        timestamp = to_utc(datetime.fromisoformat(str(payload["timestamp"])))
    except (KeyError, ValueError):
        timestamp = datetime.now(timezone.utc)
    return AgentEvent(
        event_type=EventType(payload["event_type"]),
        source_agent=str(payload.get("source_agent") or "ingestion-pipeline"),
        data=dict(payload.get("data") or {}),
        timestamp=timestamp,
        correlation_id=str(payload.get("correlation_id") or ""),
        tenant_id=str(payload["tenant_id"]),
    )


class IngestEvents:
    def __init__(self) -> None:
        self._sink: Sink | None = None
        self._bus: MessageBus | None = None

    def deliver_locally(self, sink: Sink | None) -> None:
        """This process runs the agents: hand events to ``sink`` directly."""
        self._sink = sink

    def publish_to(self, bus: MessageBus | None) -> None:
        """This process doesn't run the agents: publish events on ``bus``."""
        self._bus = bus

    async def publish(self, event: AgentEvent) -> None:
        """Best effort: an event that can't be delivered is logged, never raised."""
        if not event.tenant_id:
            event.tenant_id = get_tenant_id()
        try:
            if self._sink is not None:
                await self._sink(event)
            elif self._bus is not None:
                await self._bus.publish(INGEST_EVENTS_TOPIC, _payload(event), sender=event.source_agent)
            else:
                logger.debug("No agents to receive %s; dropped", event.event_type.value)
        except Exception:
            logger.warning("Ingest event %s not delivered", event.event_type.value, exc_info=True)

    def forward_from(self, bus: MessageBus, sink: Sink) -> None:
        """Worker side: deliver events other processes published to ``sink``, in their tenant."""

        async def handle(message: BusMessage) -> dict[str, object]:
            try:
                event = _event(message.payload)
            except (KeyError, ValueError, TypeError):
                logger.warning("Malformed ingest event on %s; skipped", INGEST_EVENTS_TOPIC)
                return {}
            age = datetime.now(timezone.utc) - event.timestamp
            if age > MAX_EVENT_AGE:
                logger.info("Skipped a %s event from %s ago", event.event_type.value, age)
                return {}
            caller = get_tenant_id()
            set_tenant_id(event.tenant_id)
            try:
                await sink(event)
            finally:
                set_tenant_id(caller)
            return {}

        bus.subscribe(INGEST_EVENTS_TOPIC, handle)


ingest_events = IngestEvents()
