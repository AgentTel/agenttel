"""Event bridge — forwards coordinator events to the platform bus for durable delivery.

The bridge subscribes to all event types on the coordinator and publishes
each event to the platform bus (Redis Streams when available, InMemoryBus
as fallback). This provides:
  - Durable event delivery across process restarts
  - Cross-process event distribution (multi-worker deployments)
  - Event replay for agents that were temporarily down

The bridge is a coordinator subscriber — it does NOT modify coordinator.py.
"""

from __future__ import annotations

import logging

from agenttel_server.agents.coordinator import coordinator
from agenttel_server.models.events import AgentEvent, all_event_types
from agenttel_server.platform.bus import create_bus
from agenttel_server.platform.bus.base import MessageBus

logger = logging.getLogger(__name__)

_BRIDGE_AGENT_ID = "event-bridge"


class EventBridge:
    """Forwards coordinator events to the platform bus."""

    def __init__(self, bus: MessageBus | None = None) -> None:
        self._bus = bus
        self._running = False

    async def start(self) -> None:
        """Subscribe to all event types on the coordinator."""
        if self._running:
            return

        if self._bus is None:
            self._bus = create_bus()

        for event_type in all_event_types():
            coordinator.subscribe(_BRIDGE_AGENT_ID, event_type, self._forward_event)

        self._running = True
        logger.info(
            "EventBridge: started — forwarding %d event types to platform bus",
            len(all_event_types()),
        )

    async def stop(self) -> None:
        """Unsubscribe from all event types."""
        if not self._running:
            return

        for event_type in all_event_types():
            coordinator.unsubscribe(_BRIDGE_AGENT_ID, event_type)

        self._running = False
        logger.info("EventBridge: stopped")

    async def _forward_event(self, event: AgentEvent) -> None:
        """Forward a single event to the platform bus."""
        if self._bus is None:
            return

        try:
            payload: dict[str, object] = {
                "event_type": event.event_type.value,
                "source_agent": event.source_agent,
                "data": event.data,
                "timestamp": event.timestamp.isoformat(),
                "correlation_id": event.correlation_id,
                "tenant_id": event.tenant_id,
            }
            await self._bus.publish(
                topic=f"events.{event.event_type.value}",
                payload=payload,
                sender=event.source_agent,
            )
        except Exception:
            logger.warning(
                "EventBridge: failed to forward %s from %s",
                event.event_type.value,
                event.source_agent,
                exc_info=True,
            )


# Singleton
event_bridge = EventBridge()
