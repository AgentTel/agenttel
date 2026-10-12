"""EventBus — broadcasts real-time events to connected WebSocket clients."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

from fastapi import WebSocket

from agenttel_server.platform.context import get_tenant_id

logger = logging.getLogger(__name__)


class EventBus:
    """Manages WebSocket client connections and broadcasts events.

    Each connected WebSocket is associated with a tenant_id so that events
    can be selectively broadcast only to clients belonging to the same tenant.
    """

    def __init__(self) -> None:
        self._clients: dict[WebSocket, str] = {}  # ws -> tenant_id

    def connect(self, ws: WebSocket, tenant_id: str = "default") -> None:
        self._clients[ws] = tenant_id
        logger.info(
            "WebSocket client connected (tenant=%s, %d total)",
            tenant_id,
            len(self._clients),
        )

    def disconnect(self, ws: WebSocket) -> None:
        self._clients.pop(ws, None)
        logger.info("WebSocket client disconnected (%d total)", len(self._clients))

    @property
    def client_count(self) -> int:
        return len(self._clients)

    async def publish(
        self,
        event_type: str,
        data: dict[str, object],
        agent_id: str | None = None,
        tenant_id: str | None = None,
        broadcast: bool = False,
    ) -> None:
        """Broadcast an event to connected WebSocket clients.

        When *broadcast* is ``True``, the event is sent to ALL connected
        clients regardless of tenant (used for platform-wide events like
        the LLM killswitch).

        When *tenant_id* is provided, only clients belonging to that tenant
        receive the message.  When *tenant_id* is ``None``, auto-reads from
        the tenant ContextVar — ensuring all callers get tenant filtering
        without explicit changes.
        """
        if not self._clients:
            return

        # Auto-fill tenant_id from ContextVar if not explicitly passed
        if not broadcast and tenant_id is None:
            tenant_id = get_tenant_id()

        message: dict[str, object] = {
            "type": event_type,
            "data": data,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        if agent_id is not None:
            message["agent_id"] = agent_id

        payload = json.dumps(message, default=str)
        stale: list[WebSocket] = []

        for ws, ws_tenant in self._clients.items():
            # If tenant_id filtering is active, only send to matching clients
            if not broadcast and tenant_id is not None and ws_tenant != tenant_id:
                continue
            try:
                await ws.send_text(payload)
            except Exception:
                stale.append(ws)

        for ws in stale:
            self._clients.pop(ws, None)


# Singleton
event_bus = EventBus()
