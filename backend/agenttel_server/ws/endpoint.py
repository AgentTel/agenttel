"""WebSocket endpoints at /ws/events and /ws/notifications.

Both only send: what a client sends is read to notice a disconnect and then
dropped, so there are no client actions to refuse in a read-only demo, whose
visitors connect without a token and watch the install's own tenant.
"""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from agenttel_server.auth.dependencies import PLATFORM_TENANT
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


async def _verify_ws_token(token: str) -> str | None:
    """The tenant of the active user this JWT is for, as ``get_current_user`` reads one; None on failure.

    Looked up at connect: an open socket isn't checked again.
    """
    try:
        from agenttel_server.auth.jwt import JWTManager
        from agenttel_server.auth.storage import auth_storage

        jwt_mgr = JWTManager(
            secret_key=settings.jwt_secret_key,
            access_token_expire_minutes=settings.jwt_expire_minutes,
        )
        payload = jwt_mgr.verify_token(token)
        user = await auth_storage.get_user_by_id(payload["sub"])
    except Exception:
        return None
    return user.tenant_id if user is not None and user.is_active else None


async def _ws_tenant(ws: WebSocket) -> str | None:
    """The tenant whose events the socket gets, or None once it's closed for want of a login.

        auth off ──────────────────────────────▶ "default"
        a valid token ─────────────────────────▶ its tenant
        no token, in a read-only demo ─────────▶ the install's own tenant
        no token, or an invalid one ───────────▶ closed with 4001
    """
    if not settings.auth_enabled:
        return PLATFORM_TENANT
    token = ws.query_params.get("token")
    if not token:
        if settings.read_only_demo:
            return PLATFORM_TENANT
        await ws.close(code=4001, reason="Authentication required")
        return None
    tid = await _verify_ws_token(token)
    if tid is None:
        await ws.close(code=4001, reason="Invalid or expired token")
    return tid


@router.websocket("/ws/events")
async def ws_events(ws: WebSocket) -> None:
    tenant_id = await _ws_tenant(ws)
    if tenant_id is None:
        return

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
    if await _ws_tenant(ws) is None:
        return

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
