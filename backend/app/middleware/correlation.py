"""Correlation ID middleware — propagates X-Request-ID and W3C traceparent."""

from __future__ import annotations

import contextvars
import secrets

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response
from ulid import ULID

_request_id_ctx: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "request_id", default=None
)

_trace_id_ctx: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "trace_id", default=None
)


def get_request_id() -> str | None:
    """Return the current request's correlation ID, or None outside a request."""
    return _request_id_ctx.get()


def get_trace_id() -> str | None:
    """Return the current request's W3C trace ID, or None outside a request."""
    return _trace_id_ctx.get()


def _parse_traceparent(header: str) -> tuple[str, str, str] | None:
    """Parse W3C traceparent header: ``00-{trace_id}-{parent_id}-{flags}``.

    Returns (trace_id, parent_id, flags) or None if malformed.
    """
    parts = header.strip().split("-")
    if len(parts) != 4:
        return None
    version, trace_id, parent_id, flags = parts
    if len(trace_id) != 32 or len(parent_id) != 16 or len(flags) != 2:
        return None
    return trace_id, parent_id, flags


def _generate_traceparent(trace_id: str | None = None) -> tuple[str, str]:
    """Generate a W3C traceparent header value and return (trace_id, header).

    If *trace_id* is provided, reuses it with a new span ID.
    """
    if not trace_id:
        trace_id = secrets.token_hex(16)  # 32 hex chars = 128-bit
    span_id = secrets.token_hex(8)  # 16 hex chars = 64-bit
    header = f"00-{trace_id}-{span_id}-01"
    return trace_id, header


class CorrelationIdMiddleware(BaseHTTPMiddleware):
    """Reads X-Request-ID and W3C ``traceparent`` from inbound headers (or
    generates them) and echoes both back on the response.

    The ``traceparent`` header enables browser clients to correlate their
    frontend traces with backend processing via the shared trace ID.
    """

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        request_id = request.headers.get("x-request-id") or str(ULID())

        # Parse inbound traceparent or generate a new one
        inbound_tp = request.headers.get("traceparent", "")
        parsed = _parse_traceparent(inbound_tp) if inbound_tp else None
        if parsed:
            trace_id, _response_tp = _generate_traceparent(trace_id=parsed[0])
        else:
            trace_id, _response_tp = _generate_traceparent()

        rid_token = _request_id_ctx.set(request_id)
        tid_token = _trace_id_ctx.set(trace_id)
        try:
            response = await call_next(request)
            response.headers["X-Request-ID"] = request_id
            response.headers["traceparent"] = _response_tp
            return response
        finally:
            _request_id_ctx.reset(rid_token)
            _trace_id_ctx.reset(tid_token)
