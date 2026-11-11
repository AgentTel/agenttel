"""READ_ONLY_DEMO: a public demo refuses every change, in one place no new route can miss.

    GET, HEAD, OPTIONS ──────────────────────────▶ through
    POST /api/auth/login, /api/auth/logout ──────▶ through: signing in changes nothing shared
                                                   (signing out is the browser dropping its token today)
    POST /api/auth/ws-ticket ────────────────────▶ through: a signed-in visitor's socket needs one,
                                                   and it is theirs alone for 30 seconds
    ingest (/v1/*, /api/ingest/spans) ───────────▶ through: the route checks the ingest key,
                                                   so the demo's traffic generator keeps sending
    any other method on any path ────────────────▶ 403 read_only_demo, before the body is read
    a notification channel, read ────────────────▶ config and config_display {}: hide_channel_config

Every path, not only /api: POST /mcp can create SLOs too. Sign-up, adding users and
password changes are refused like everything else. A pure ASGI middleware, so a
refused request costs no body read; the setting is read per request. WebSockets
pass: /ws/events takes no actions from the client (ws/endpoint.py). Agents act
without HTTP, so they carry on.
"""

from __future__ import annotations

import json

from starlette.types import ASGIApp, Receive, Scope, Send

from agenttel_server.auth.errors import READ_ONLY_DEMO, coded_error
from agenttel_server.config import settings
from agenttel_server.middleware.load_shedding import INGEST_PATH_PREFIXES

READ_ONLY_DEMO_MESSAGE = "This is a read-only demo"
READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
ALLOWED_PATHS = frozenset({"/api/auth/login", "/api/auth/logout", "/api/auth/ws-ticket"})

_REFUSED_BODY = json.dumps(coded_error(READ_ONLY_DEMO, READ_ONLY_DEMO_MESSAGE)).encode()


def demo_allows(method: str, path: str) -> bool:
    return method in READ_METHODS or path in ALLOWED_PATHS or path.startswith(INGEST_PATH_PREFIXES)


def hide_channel_config(channel: dict) -> dict:
    """A notification channel as a read-only demo shows it: ``config`` and
    ``config_display`` are ``{}``, so no webhook URL, token or address (not even
    masked) reaches a visitor. Unchanged outside a demo."""
    if not settings.read_only_demo:
        return channel
    hidden = {**channel, "config": {}}
    if "config_display" in channel:
        hidden["config_display"] = {}
    return hidden


def hide_delivery_note(record: dict) -> dict:
    """A notification record as a read-only demo shows it: a failure's ``note`` can
    name a channel's host, so it is left out. Unchanged outside a demo."""
    return {**record, "note": None} if settings.read_only_demo else record


class ReadOnlyDemo:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or not settings.read_only_demo
            or demo_allows(scope["method"], scope["path"])
        ):
            await self.app(scope, receive, send)
            return
        await send({
            "type": "http.response.start",
            "status": 403,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(_REFUSED_BODY)).encode()),
            ],
        })
        await send({"type": "http.response.body", "body": _REFUSED_BODY})
