"""Correlation ID middleware — propagates X-Request-ID through each request."""

from __future__ import annotations

import contextvars

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response
from ulid import ULID

_request_id_ctx: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "request_id", default=None
)


def get_request_id() -> str | None:
    """Return the current request's correlation ID, or None outside a request."""
    return _request_id_ctx.get()


class CorrelationIdMiddleware(BaseHTTPMiddleware):
    """Reads X-Request-ID from inbound headers (or generates a ULID) and
    stores it in a contextvar so structured logging can include it.  The
    same ID is echoed back on the response."""

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        request_id = request.headers.get("x-request-id") or str(ULID())
        token = _request_id_ctx.set(request_id)
        try:
            response = await call_next(request)
            response.headers["X-Request-ID"] = request_id
            return response
        finally:
            _request_id_ctx.reset(token)
