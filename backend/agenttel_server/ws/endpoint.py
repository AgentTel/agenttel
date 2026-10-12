"""WebSocket endpoints at /ws/events and /ws/notifications."""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from agenttel_server.config import settings
from agenttel_server.ws.events import event_bus

logger = logging.getLogger(__name__)

router = APIRouter()

PING_INTERVAL_SECONDS = 30

# Notification WebSocket client tracking.
#
# DEAD CODE — `/ws/notifications` and `broadcast_notification` below are
# defined but have zero callers anywhere in the codebase (frontend or
# backend). Before wiring this up, replace `_notification_clients` with a
# `dict[WebSocket, str]` mapping ws → tenant_id (the handshake already
# computes tenant_id but currently throws it away) and have
# `broadcast_notification` filter by tenant — otherwise it will broadcast
# tenant-scoped payloads to every connected client. See `event_bus` /
# `/ws/events` above for the correct tenant-filtered pattern.
_notification_clients: set[WebSocket] = set()


def _verify_ws_token(token: str) -> str | None:
    """Verify a JWT token and return the tenant_id, or None on failure."""
    try:
        from agenttel_server.auth.jwt import JWTManager

        jwt_mgr = JWTManager(
            secret_key=settings.jwt_secret_key,
            access_token_expire_minutes=settings.jwt_expire_minutes,
        )
        payload = jwt_mgr.verify_token(token)
        return payload.get("tid", "default")
    except Exception:
        return None


@router.websocket("/ws/events")
async def ws_events(ws: WebSocket) -> None:
    tenant_id = "default"

    if settings.auth_enabled:
        token = ws.query_params.get("token")
        if not token:
            await ws.close(code=4001, reason="Authentication required")
            return
        tid = _verify_ws_token(token)
        if tid is None:
            await ws.close(code=4001, reason="Invalid or expired token")
            return
        tenant_id = tid

    await ws.accept()
    event_bus.connect(ws, tenant_id=tenant_id)

    try:
        while True:
            # Wait for a client message or ping timeout.
            # The client can send pings/pongs; we just need to
            # keep reading so we detect disconnects promptly.
            try:
                await asyncio.wait_for(
                    ws.receive_text(), timeout=PING_INTERVAL_SECONDS
                )
            except asyncio.TimeoutError:
                # Send a ping frame to keep the connection alive
                await ws.send_json({"type": "ping"})
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.debug("WebSocket error", exc_info=True)
    finally:
        event_bus.disconnect(ws)


@router.websocket("/ws/notifications")
async def ws_notifications(ws: WebSocket) -> None:
    """WebSocket endpoint for real-time notification delivery.

    Clients connect here to receive push notifications (inbox alerts,
    agent action summaries, incident updates) without polling.
    """
    tenant_id = "default"

    if settings.auth_enabled:
        token = ws.query_params.get("token")
        if not token:
            await ws.close(code=4001, reason="Authentication required")
            return
        tid = _verify_ws_token(token)
        if tid is None:
            await ws.close(code=4001, reason="Invalid or expired token")
            return
        tenant_id = tid  # noqa: F841

    await ws.accept()
    _notification_clients.add(ws)

    try:
        while True:
            try:
                await asyncio.wait_for(
                    ws.receive_text(), timeout=PING_INTERVAL_SECONDS
                )
            except asyncio.TimeoutError:
                await ws.send_json({"type": "ping"})
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.debug("Notification WebSocket error", exc_info=True)
    finally:
        _notification_clients.discard(ws)


async def broadcast_notification(payload: dict) -> None:
    """Broadcast a notification to all connected notification WebSocket clients."""
    dead: list[WebSocket] = []
    for ws in _notification_clients:
        try:
            await ws.send_json(payload)
        except Exception:
            dead.append(ws)
    for ws in dead:
        _notification_clients.discard(ws)
