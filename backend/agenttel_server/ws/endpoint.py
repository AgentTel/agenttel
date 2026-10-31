"""WebSocket endpoints at /ws/events and /ws/notifications.

Both only send: what a client sends is read to notice a disconnect and then
dropped, so there are no client actions to refuse in a read-only demo, whose
visitors connect without a token and watch the install's own tenant.

A socket opened with a token is checked again on every tick:

    deactivated, in this process ──▶ closed at once with 4001 (EventBus.close_user, on both routes)
    deactivated by another worker ─▶ closed with 4001 on the next tick
    the token has expired ─────────▶ closed with 4001 on the next tick
    the store can't answer ────────▶ left open until a tick it can: a database blip mustn't sign everyone out
    the ping can't go out ─────────▶ closed with 1013 once it has waited as long as an event may

Whichever it is, a client that answers nothing loses its connection (events.close_socket). The same
goes for a handler that ends any other way, such as a ping that fails because uvicorn's keepalive has
closed the socket: that close waits on a buffer the client isn't draining, so each handler's end cuts it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import NamedTuple

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from agenttel_server.auth.dependencies import PLATFORM_TENANT
from agenttel_server.auth.models import UserResponse
from agenttel_server.config import settings
from agenttel_server.ws import events
from agenttel_server.ws.events import (
    WS_AUTH_FAILED,
    WS_TOO_SLOW,
    close_socket,
    cut_after_close_wait,
    event_bus,
)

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


async def _token_user(token: str) -> UserResponse | None:
    """The active user this JWT is for, as ``get_current_user`` reads one. None when there is no such
    user or the token is no good; raises when the store can't answer."""
    from agenttel_server.auth.jwt import JWTManager
    from agenttel_server.auth.storage import auth_storage

    jwt_mgr = JWTManager(
        secret_key=settings.jwt_secret_key,
        access_token_expire_minutes=settings.jwt_expire_minutes,
    )
    try:
        payload = jwt_mgr.verify_token(token)
    except Exception:
        return None
    user = await auth_storage.get_user_by_id(payload["sub"])
    return user if user is not None and user.is_active else None


async def _verify_ws_token(token: str) -> UserResponse | None:
    """``_token_user``, for a socket about to open: any failure is a refusal, as nothing is open yet."""
    try:
        return await _token_user(token)
    except Exception:
        return None


async def _token_still_good(token: str, tenant_id: str) -> bool:
    try:
        user = await _token_user(token)
    except Exception:
        logger.warning("Couldn't check an open WebSocket's user", exc_info=True)
        return True
    return user is not None and user.tenant_id == tenant_id


async def _hold_open(ws: WebSocket, tenant_id: str) -> None:
    """Read until the client goes, and on each tick check its login and ping it.

    The tick runs on a clock, not when the client goes quiet, or a client sending something
    every few seconds would never be checked. A read cut off by the tick loses nothing we keep.
    """
    token = ws.query_params.get("token") if settings.auth_enabled else None
    next_tick = time.monotonic() + PING_INTERVAL_SECONDS
    while True:
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(ws.receive_text(), timeout=max(next_tick - time.monotonic(), 0))
        if time.monotonic() < next_tick:
            continue
        next_tick = time.monotonic() + PING_INTERVAL_SECONDS
        if token and not await _token_still_good(token, tenant_id):
            await close_socket(ws)
            return
        try:
            await asyncio.wait_for(ws.send_json({"type": "ping"}), events.SEND_WAIT_SECONDS)
        except TimeoutError:
            await close_socket(ws, WS_TOO_SLOW, "Not reading fast enough")
            return


class _SocketLogin(NamedTuple):
    tenant_id: str
    user_id: str | None = None


async def _socket_login(ws: WebSocket) -> _SocketLogin | None:
    """Whose events the socket gets and who it's for, or None once it's closed for want of a login.

        auth off ──────────────────────────────▶ "default"
        a valid token ─────────────────────────▶ its user and their tenant
        no token, in a read-only demo ─────────▶ the install's own tenant
        no token, or an invalid one ───────────▶ closed with 4001
    """
    if not settings.auth_enabled:
        return _SocketLogin(PLATFORM_TENANT)
    token = ws.query_params.get("token")
    if not token:
        if settings.read_only_demo:
            return _SocketLogin(PLATFORM_TENANT)
        await ws.close(code=WS_AUTH_FAILED, reason="Authentication required")
        return None
    user = await _verify_ws_token(token)
    if user is None:
        await ws.close(code=WS_AUTH_FAILED, reason="Invalid or expired token")
        return None
    return _SocketLogin(user.tenant_id, user.id)


@router.websocket("/ws/events")
async def ws_events(ws: WebSocket) -> None:
    login = await _socket_login(ws)
    if login is None:
        return

    await ws.accept()
    event_bus.connect(ws, tenant_id=login.tenant_id, user_id=login.user_id)

    try:
        await _hold_open(ws, login.tenant_id)
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.debug("WebSocket error", exc_info=True)
    finally:
        event_bus.disconnect(ws)
        cut_after_close_wait(ws)


@router.websocket("/ws/notifications")
async def ws_notifications(ws: WebSocket) -> None:
    """WebSocket endpoint for real-time notification delivery.

    Clients connect here to receive push notifications (inbox alerts,
    agent action summaries, incident updates) without polling.
    """
    login = await _socket_login(ws)
    if login is None:
        return

    await ws.accept()
    _notification_clients.add(ws)
    if login.user_id is not None:
        event_bus.watch(ws, login.user_id)

    try:
        await _hold_open(ws, login.tenant_id)
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.debug("Notification WebSocket error", exc_info=True)
    finally:
        _notification_clients.discard(ws)
        event_bus.unwatch(ws)
        cut_after_close_wait(ws)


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
