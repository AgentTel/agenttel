"""Simple in-memory token-bucket rate limiter per client IP."""

from __future__ import annotations

import time

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Token-bucket rate limiter keyed by client IP.

    Parameters
    ----------
    app:
        The ASGI application.
    requests_per_minute:
        Maximum sustained request rate per IP.  Tokens are refilled
        continuously at this rate.
    """

    def __init__(self, app: object, requests_per_minute: int = 120) -> None:  # noqa: ANN001
        super().__init__(app)  # type: ignore[arg-type]
        self.rate = requests_per_minute / 60.0  # tokens per second
        self.max_tokens = float(requests_per_minute)
        # {ip: (tokens_remaining, last_refill_timestamp)}
        self._buckets: dict[str, tuple[float, float]] = {}

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        client_ip = request.client.host if request.client else "unknown"
        now = time.monotonic()

        tokens, last_refill = self._buckets.get(client_ip, (self.max_tokens, now))

        # Refill tokens based on elapsed time
        elapsed = now - last_refill
        tokens = min(self.max_tokens, tokens + elapsed * self.rate)

        if tokens < 1.0:
            return JSONResponse(
                status_code=429,
                content={"error": "Rate limit exceeded"},
            )

        # Consume one token
        tokens -= 1.0
        self._buckets[client_ip] = (tokens, now)

        return await call_next(request)
