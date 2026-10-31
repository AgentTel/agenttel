"""EventBus — broadcasts real-time events to connected WebSocket clients."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone

from fastapi import WebSocket

from agenttel_server.platform.context import get_tenant_id
from agenttel_server.ws.transport import transport_of

logger = logging.getLogger(__name__)

# The close code that tells a client its login is no good, so it shouldn't reconnect with it.
WS_AUTH_FAILED = 4001
_AUTH_FAILED_REASON = "Invalid or expired token"
# "Try again later": the app's client reconnects on anything but 4001.
WS_TOO_SLOW = 1013
_TOO_SLOW_REASON = "Not reading fast enough"
# How long a client gets to answer a close. Then the connection is cut (close_socket).
CLOSE_WAIT_SECONDS = 5.0
# How long a send may wait on one client before it is given up on. A send only waits once the
# client's kernel buffers and the server's 64 KiB are full. A working client on a poor link gets past
# that in a few seconds: a dropped wifi or a change of network stalls TCP for up to about 7 (retries
# at 1, 2 and 4 seconds), and 48 KiB at 64 kbit/s takes 6. So this is above those. But those 48 KiB
# aren't a limit: sends already waiting are all let go together and each writes without checking
# again, so a burst can leave more than 10 seconds' worth for a slow link, and the next send then
# drops a client that was working. That client reconnects, which is why this isn't longer. It stays
# this short because a request publishing an event can wait this long.
SEND_WAIT_SECONDS = 10.0


def cut_after_close_wait(ws: WebSocket) -> bool:
    """Abort this socket's transport ``CLOSE_WAIT_SECONDS`` from now, which is safe on one that has gone.

    A transport's own close waits for its buffer to drain, so this is what ends a connection whose
    client doesn't read, however it came to be closing: here, or by uvicorn's keepalive. False when
    it can't be reached (ws/transport.py): nothing in this process can end the connection then.
    """
    transport = transport_of(ws)
    if transport is None:
        return False
    asyncio.get_running_loop().call_later(CLOSE_WAIT_SECONDS, transport.abort)
    return True


def cut_ended_socket(ws: WebSocket) -> None:
    """``cut_after_close_wait`` for a socket whose handler has ended. It can't tell a client that has
    gone from one that stopped reading, so when nothing can end the connection the log says what that means."""
    if not cut_after_close_wait(ws):
        logger.warning("A WebSocket's handler has ended and its connection can't be reached: if its client stopped reading, it stays until the client goes")


async def close_socket(ws: WebSocket, code: int = WS_AUTH_FAILED, reason: str = _AUTH_FAILED_REASON) -> None:
    """Close a socket and end its connection, whatever its client does, in at most ``CLOSE_WAIT_SECONDS``.

    A full buffer keeps the close frame from going out at all. When the transport can't be reached
    the connection stays until the client goes.
    """
    reachable = cut_after_close_wait(ws)
    try:
        await asyncio.wait_for(ws.close(code=code, reason=reason), CLOSE_WAIT_SECONDS)
    except TimeoutError:
        if not reachable:
            logger.warning("A WebSocket client isn't reading and its connection can't be reached: it stays until the client goes")
    except Exception:
        logger.debug("Closing a WebSocket failed", exc_info=True)


class EventBus:
    """Manages WebSocket client connections and broadcasts events.

    Each connected WebSocket is associated with a tenant_id so that events
    can be selectively broadcast only to clients belonging to the same tenant.
    """

    def __init__(self) -> None:
        self._clients: dict[WebSocket, str] = {}  # ws -> tenant_id
        # ws -> the signed-in user it's for, when there is one. A socket that gets no events is here too.
        self._users: dict[WebSocket, str] = {}
        self._closing: set[asyncio.Task[None]] = set()  # the loop holds only a weak reference to a task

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

    def watch(self, ws: WebSocket, user_id: str) -> None:
        """Have ``close_user`` close this socket too, though it gets no events (/ws/notifications)."""
        self._users[ws] = user_id

    def unwatch(self, ws: WebSocket) -> None:
        self._users.pop(ws, None)

    def close_user(self, user_id: str) -> asyncio.Task[None] | None:
        """Close this process's sockets for a user who can no longer sign in, and send them nothing more.

        This returns once they are forgotten: the closes run in a background task (``close_socket``),
        so the caller doesn't wait on the user's own client and one that never answers holds up
        nobody. Another worker's sockets notice on their next tick (ws/endpoint.py).
        """
        sockets = [ws for ws, user in self._users.items() if user == user_id]
        if not sockets:
            return None
        for ws in sockets:
            self._forget(ws)
        return self._close_later(sockets, WS_AUTH_FAILED, _AUTH_FAILED_REASON)

    def _close_later(self, sockets: list[WebSocket], code: int, reason: str) -> asyncio.Task[None]:
        task = asyncio.create_task(self._close_all(sockets, code, reason))
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)
        return task

    async def _close_all(self, sockets: list[WebSocket], code: int, reason: str) -> None:
        await asyncio.gather(*(close_socket(ws, code, reason) for ws in sockets))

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

        Clients are sent to at the same time, each for at most ``SEND_WAIT_SECONDS``, and one
        that doesn't take it in that time is forgotten and closed. So a stalled client costs its
        publish that wait once and never again. No other client waits for this event, but a publisher's
        next event can wait up to those 10 seconds, since this returns once every send has ended. The
        callers include request handlers: an unbounded send here held their answers until the client went.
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

        # A copy: a client can come or go during the awaits below.
        await asyncio.gather(*(
            self._send(ws, payload)
            for ws, ws_tenant in list(self._clients.items())
            # If tenant_id filtering is active, only send to matching clients
            if broadcast or tenant_id is None or ws_tenant == tenant_id
        ))

    async def _send(self, ws: WebSocket, payload: str) -> None:
        try:
            await asyncio.wait_for(ws.send_text(payload), SEND_WAIT_SECONDS)
        except Exception as exc:
            # Closed too, or a client still connected would just stop getting events without knowing.
            # Another publish or a deactivation may have got there first.
            if ws in self._clients:
                logger.info("Dropping a WebSocket client: its send ended in %s", type(exc).__name__)
                self._forget(ws)
                self._close_later([ws], WS_TOO_SLOW, _TOO_SLOW_REASON)


# Singleton
event_bus = EventBus()
