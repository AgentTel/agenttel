"""Structured JSON logging for the platform."""

from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timezone


class JSONFormatter(logging.Formatter):
    """Formats log records as single-line JSON objects."""

    def format(self, record: logging.LogRecord) -> str:
        # Try to get the correlation request_id from contextvars
        request_id: str | None = None
        try:
            from agenttel_server.middleware.correlation import get_request_id

            request_id = get_request_id()
        except Exception as e:  # noqa: F841
            pass

        log_entry: dict[str, object] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "message": record.getMessage(),
            "logger": record.name,
        }
        if request_id is not None:
            log_entry["request_id"] = request_id

        # Include exception info if present
        if record.exc_info and record.exc_info[0] is not None:
            log_entry["exception"] = self.formatException(record.exc_info)

        return json.dumps(log_entry, default=str)


# uvicorn's lines that carry a request's path with its query string, and where the path is in their
# args (uvicorn/protocols/http/*_impl.py and protocols/websockets/*_impl.py, and the websockets
# library's handshake lines, which uvicorn has it log on uvicorn.error; tests/test_log_query_strings.py
# reads the installed packages and fails on a line this misses).
_PATH_ARG: dict[str, int] = {
    '%s - "%s %s HTTP/%s" %d': 2,  # uvicorn.access: client, method, path, HTTP version, status
    '%s - "WebSocket %s" [accepted]': 1,  # uvicorn.error: client, path
    '%s - "WebSocket %s" 403': 1,  # a socket closed before it was accepted
    '%s - "WebSocket %s" %d': 1,  # a socket answered with an HTTP response; then the status
    # At debug, websockets logs the handshake's request line before the app has seen it.
    "< GET %s HTTP/1.1": 0,  # websockets.legacy (uvicorn's "websockets"), and websockets < 17
    "< %s %s %s": 1,  # websockets >= 17 (uvicorn's "websockets-sansio"): method, path, protocol
}
QUERY_STRING_LOGGERS = ("uvicorn.error", "uvicorn.access")


class DropQueryStrings(logging.Filter):
    """uvicorn's request and WebSocket lines with the path only: a query string can hold a socket's
    ticket, or whatever a link carries. Every other record goes through as it is.

    uvicorn's TRACE level (``uvicorn.asgi``) logs each request's whole ASGI scope, query string and
    all: it is for a machine whose logs are as secret as its traffic (docs/api/websocket.md)."""

    def filter(self, record: logging.LogRecord) -> bool:
        at = _PATH_ARG.get(record.msg) if isinstance(record.msg, str) else None
        args = record.args
        if at is not None and isinstance(args, tuple) and len(args) > at and isinstance(args[at], str):
            record.args = (*args[:at], args[at].split("?", 1)[0], *args[at + 1:])
        return True


def setup_logging(level: str = "INFO") -> None:
    """Configure root logger with structured JSON output on stderr."""
    root = logging.getLogger()
    root.setLevel(level.upper())

    # Remove existing handlers to avoid duplicate output
    for handler in root.handlers[:]:
        root.removeHandler(handler)

    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JSONFormatter())
    root.addHandler(handler)

    # Quieten noisy third-party loggers
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    # uvicorn logs each socket's and request's URL, and a query string can hold a secret (#407).
    for name in QUERY_STRING_LOGGERS:
        named = logging.getLogger(name)
        if not any(isinstance(f, DropQueryStrings) for f in named.filters):
            named.addFilter(DropQueryStrings())
    # These log each request's URL, and an LLM base URL can hold a gateway's key in its path or
    # query. Current provider SDKs use httpx2; the SDKs' own loggers print the URL at DEBUG.
    for name in ("httpx", "httpcore", "httpx2", "httpcore2", "openai", "anthropic"):
        logging.getLogger(name).setLevel(logging.WARNING)
