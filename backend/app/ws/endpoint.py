"""WebSocket endpoint at /ws/events."""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.ws.events import event_bus

logger = logging.getLogger(__name__)

router = APIRouter()

PING_INTERVAL_SECONDS = 30


@router.websocket("/ws/events")
async def ws_events(ws: WebSocket) -> None:
    await ws.accept()
    event_bus.connect(ws)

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
    except Exception as e:
        logger.debug("WebSocket error", exc_info=True)
    finally:
        event_bus.disconnect(ws)
