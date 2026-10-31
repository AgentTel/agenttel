"""A websocket's transport: the only thing that can end a connection whose client stopped reading.

ASGI has no way to cut a connection. ``websocket.close`` waits until the client's buffer has room,
and once the app has finished the server's ``transport.close()`` waits for that buffer to drain,
so a client that never reads holds the connection for as long as it lives. Only ``abort()`` ends it.

uvicorn hands the app a bound method of its protocol as ``send``, and the protocol holds the
transport. This reads it there, so it has to sit where nothing has wrapped ``send`` yet: outermost.
Under uvicorn's trace logging or another ASGI server there is none to find, and ``transport_of``
says so with None.
"""

from __future__ import annotations

from asyncio import Transport
from typing import Any

from fastapi import WebSocket

_SCOPE_KEY = "agenttel.transport"


class WebSocketTransportMiddleware:
    """Keeps a websocket's transport in its scope, when the server's ``send`` shows one."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "websocket":
            transport = getattr(getattr(send, "__self__", None), "transport", None)
            if callable(getattr(transport, "abort", None)):
                scope[_SCOPE_KEY] = transport
        await self.app(scope, receive, send)


def transport_of(ws: WebSocket) -> Transport | None:
    scope = getattr(ws, "scope", None)
    return scope.get(_SCOPE_KEY) if isinstance(scope, dict) else None
