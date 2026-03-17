"""WebSocket endpoint at /ws/events."""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.config import settings
from app.ws.events import event_bus

logger = logging.getLogger(__name__)

router = APIRouter()

PING_INTERVAL_SECONDS = 30


def _verify_ws_token(token: str) -> str | None:
    """Verify a JWT token and return the tenant_id, or None on failure."""
    try:
        from app.auth.jwt import JWTManager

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
