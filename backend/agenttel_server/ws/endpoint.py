"""WebSocket endpoints at /ws/events and /ws/notifications.

Both only send: what a client sends is read to notice a disconnect and then
dropped, so there are no client actions to refuse in a read-only demo, whose
visitors connect without a ticket and watch the install's own tenant.

A socket is signed in with a one-time ticket (auth/ws_tickets.py), never a login in its URL: URLs are
logged. It keeps the login the ticket was issued for, and checks it again on every tick:

    deactivated, in this process ──▶ closed at once with 4001 (EventBus.close_user, on both routes)
    deactivated by another worker ─▶ closed with 4001 on the next tick
    moved to another tenant ───────▶ closed with 4001 on the next tick
    the login has expired ─────────▶ closed with 4001 on the next tick (the JWT's exp, kept with the ticket)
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

from agenttel_server.auth import ws_tickets
from agenttel_server.auth.dependencies import PLATFORM_TENANT
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.platform import tenant_status
from agenttel_server.ws import events
from agenttel_server.ws.events import (
    WS_AUTH_FAILED,
    WS_TOO_SLOW,
    close_socket,
    cut_ended_socket,
    event_bus,
)

logger = logging.getLogger(__name__)

router = APIRouter()

PING_INTERVAL_SECONDS = 30

AUTH_REQUIRED = "Authentication required"
INVALID_LOGIN = "Invalid or expired token"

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


def _now() -> float:
    """The wall clock a login's end is read against: a JWT's exp is epoch seconds."""
    return time.time()


class _SocketLogin(NamedTuple):
    """Whose events the socket gets, and the login it was opened for: none with auth off or for a demo visitor."""

    tenant_id: str
    user_id: str | None = None
    login_expires_at: float | None = None
    token_version: int = 0


async def _login_is_good(login: _SocketLogin) -> bool:
    """The login hasn't ended, and its user is active, still in its tenant, which isn't suspended, and hasn't
    changed their password since. Raises when the store can't answer."""
    if login.login_expires_at is None or _now() >= login.login_expires_at:
        return False
    user = await auth_storage.get_user_by_id(login.user_id)
    if user is None or not user.is_active or user.tenant_id != login.tenant_id:
        return False
    if user.token_version != login.token_version:
        return False
    return not await tenant_status.is_suspended(login.tenant_id)


async def _login_still_good(login: _SocketLogin) -> bool:
    """``_login_is_good``, for an open socket: a store that can't answer leaves it open."""
    try:
        return await _login_is_good(login)
    except Exception:
        logger.warning("Couldn't check an open WebSocket's user", exc_info=True)
        return True


async def _hold_open(ws: WebSocket, login: _SocketLogin) -> None:
    """Read until the client goes, and on each tick check its login and ping it.

    The tick runs on a clock, not when the client goes quiet, or a client sending something
    every few seconds would never be checked. A read cut off by the tick loses nothing we keep.
    """
    next_tick = time.monotonic() + PING_INTERVAL_SECONDS
    while True:
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(ws.receive_text(), timeout=max(next_tick - time.monotonic(), 0))
        if time.monotonic() < next_tick:
            continue
        next_tick = time.monotonic() + PING_INTERVAL_SECONDS
        if login.user_id is not None and not await _login_still_good(login):
            await close_socket(ws)
            return
        try:
            await asyncio.wait_for(ws.send_json({"type": "ping"}), events.SEND_WAIT_SECONDS)
        except TimeoutError:
            await close_socket(ws, WS_TOO_SLOW, "Not reading fast enough")
            return


async def _redeemed(ticket: str) -> _SocketLogin | None:
    """The login a ticket opens, taking the ticket, or None: unknown, used, expired, issued with auth off, for
    a user who has since gone, or a store that can't answer. Nothing is open yet, so any doubt is a refusal."""
    try:
        held = await ws_tickets.redeem_ticket(ticket)
        if held is None:
            return None
        login = _SocketLogin(held.tenant_id, held.user_id, held.login_expires_at, held.token_version)
        return login if await _login_is_good(login) else None
    except Exception:
        logger.warning("Couldn't redeem a WebSocket ticket", exc_info=True)
        return None


async def _socket_login(ws: WebSocket) -> _SocketLogin | None:
    """Whose events the socket gets and who it's for, or None once it's closed for want of a login.

        auth off ──────────────────────────────────────▶ "default"
        a good ticket ─────────────────────────────────▶ its user, their tenant and their login's end
        no ticket, in a read-only demo ────────────────▶ the install's own tenant
        no ticket ─────────────────────────────────────▶ closed with 4001
        an unknown, used or expired ticket, or ?token= ▶ closed with 4001

    The ticket is taken before the socket is accepted. A login in ``?token=`` is never read: the old
    way in is refused like an unknown ticket, a demo's too, rather than opened as someone else.
    """
    if not settings.auth_enabled:
        return _SocketLogin(PLATFORM_TENANT)
    if "token" in ws.query_params:
        await ws.close(code=WS_AUTH_FAILED, reason=INVALID_LOGIN)
        return None
    ticket = ws.query_params.get("ticket")
    if not ticket:
        if settings.read_only_demo:
            return _SocketLogin(PLATFORM_TENANT)
        await ws.close(code=WS_AUTH_FAILED, reason=AUTH_REQUIRED)
        return None
    login = await _redeemed(ticket)
    if login is None:
        await ws.close(code=WS_AUTH_FAILED, reason=INVALID_LOGIN)
        return None
    return login


@router.websocket("/ws/events")
async def ws_events(ws: WebSocket) -> None:
    login = await _socket_login(ws)
    if login is None:
        return

    await ws.accept()
    event_bus.connect(ws, tenant_id=login.tenant_id, user_id=login.user_id)

    try:
        await _hold_open(ws, login)
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.debug("WebSocket error", exc_info=True)
    finally:
        event_bus.disconnect(ws)
        cut_ended_socket(ws)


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
        await _hold_open(ws, login)
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.debug("Notification WebSocket error", exc_info=True)
    finally:
        _notification_clients.discard(ws)
        event_bus.unwatch(ws)
        cut_ended_socket(ws)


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
