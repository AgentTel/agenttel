"""EventBus — broadcasts real-time events to connected WebSocket clients."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

from fastapi import WebSocket

from agenttel_server.platform.context import get_tenant_id

logger = logging.getLogger(__name__)

# The close code that tells a client its login is no good, so it shouldn't reconnect with it.
WS_AUTH_FAILED = 4001


class EventBus:
    """Manages WebSocket client connections and broadcasts events.

    Each connected WebSocket is associated with a tenant_id so that events
    can be selectively broadcast only to clients belonging to the same tenant.
    """

    def __init__(self) -> None:
        self._clients: dict[WebSocket, str] = {}  # ws -> tenant_id
        self._users: dict[WebSocket, str] = {}  # ws -> the signed-in user it's for, when there is one

    def connect(self, ws: WebSocket, tenant_id: str = "default", user_id: str | None = None) -> None:
        self._clients[ws] = tenant_id
        if user_id is not None:
            self._users[ws] = user_id
        logger.info(
            "WebSocket client connected (tenant=%s, %d total)",
            tenant_id,
            len(self._clients),
        )

    def disconnect(self, ws: WebSocket) -> None:
        self._forget(ws)
        logger.info("WebSocket client disconnected (%d total)", len(self._clients))

    def _forget(self, ws: WebSocket) -> None:
        self._clients.pop(ws, None)
        self._users.pop(ws, None)

    async def close_user(self, user_id: str) -> None:
        """Close this process's sockets for a user who can no longer sign in, and send them nothing more.

        Another worker's sockets notice on their next tick (ws/endpoint.py).
        """
        for ws in [ws for ws, user in self._users.items() if user == user_id]:
            self._forget(ws)
            try:
                await ws.close(code=WS_AUTH_FAILED, reason="Invalid or expired token")
            except Exception:
                logger.debug("Closing a user's WebSocket failed", exc_info=True)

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

        # A copy: a client can come or go during an await below.
        for ws, ws_tenant in list(self._clients.items()):
            # If tenant_id filtering is active, only send to matching clients
            if not broadcast and tenant_id is not None and ws_tenant != tenant_id:
                continue
            try:
                await ws.send_text(payload)
            except Exception:
                stale.append(ws)

        for ws in stale:
            self._forget(ws)


# Singleton
event_bus = EventBus()
