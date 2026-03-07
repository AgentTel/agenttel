"""EventBus — broadcasts real-time events to connected WebSocket clients."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

from fastapi import WebSocket

logger = logging.getLogger(__name__)


class EventBus:
    """Manages WebSocket client connections and broadcasts events."""

    def __init__(self) -> None:
        self._clients: set[WebSocket] = set()

    def connect(self, ws: WebSocket) -> None:
        self._clients.add(ws)
        logger.info("WebSocket client connected (%d total)", len(self._clients))

    def disconnect(self, ws: WebSocket) -> None:
        self._clients.discard(ws)
        logger.info("WebSocket client disconnected (%d total)", len(self._clients))

    @property
    def client_count(self) -> int:
        return len(self._clients)

    async def publish(
        self,
        event_type: str,
        data: dict[str, object],
        agent_id: str | None = None,
    ) -> None:
        """Broadcast an event to all connected WebSocket clients."""
        if not self._clients:
            return

        message: dict[str, object] = {
            "type": event_type,
            "data": data,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        if agent_id is not None:
            message["agent_id"] = agent_id

        payload = json.dumps(message, default=str)
        stale: list[WebSocket] = []

        for ws in self._clients:
            try:
                await ws.send_text(payload)
            except Exception as e:
                stale.append(ws)

        for ws in stale:
            self._clients.discard(ws)


# Singleton
event_bus = EventBus()
