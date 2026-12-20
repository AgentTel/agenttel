"""Distributed sliding-window rate limiter backed by Redis sorted sets.

Falls back to allowing all requests when Redis is unavailable —
in that case the in-memory ``RateLimitMiddleware`` should be used instead.
"""

from __future__ import annotations

import logging
import time

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

logger = logging.getLogger(__name__)

# Key namespace
KEY_PREFIX = "agenttel:ratelimit:"


class RedisRateLimitMiddleware(BaseHTTPMiddleware):
    """Sliding-window rate limiter using Redis sorted sets.

    Each request adds a timestamped entry to a sorted set keyed by client IP.
    Old entries outside the window are pruned, and the remaining count is
    compared against the limit.

    Parameters
    ----------
    app:
        The ASGI application.
    requests_per_minute:
        Maximum number of requests allowed per 60-second sliding window.
    """

    def __init__(self, app: object, requests_per_minute: int = 120) -> None:  # noqa: ANN001
        super().__init__(app)  # type: ignore[arg-type]
        self.requests_per_minute = requests_per_minute
        self.window_seconds = 60

    def _redis(self):
        """Return the raw redis client, or None."""
        from agenttel_server.platform.redis_client import redis_client

        if redis_client.configured:
            return redis_client.client
        return None

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        rc = self._redis()
        if rc is None:
            # Redis unavailable — allow all requests (fall back to in-memory limiter if configured)
            return await call_next(request)

        client_ip = request.client.host if request.client else "unknown"
        key = f"{KEY_PREFIX}{client_ip}"
        now = time.time()
        window_start = now - self.window_seconds

        try:
            pipe = rc.pipeline()
            # Remove entries outside the sliding window
            pipe.zremrangebyscore(key, "-inf", window_start)
            # Add current request with timestamp as score and value
            pipe.zadd(key, {f"{now}": now})
            # Count entries in the window
            pipe.zcard(key)
            # Set TTL for auto-cleanup (2x window to be safe)
            pipe.expire(key, self.window_seconds * 2)
            results = await pipe.execute()

            request_count = results[2]  # ZCARD result

            if request_count > self.requests_per_minute:
                logger.debug("Rate limit exceeded for %s: %d requests", client_ip, request_count)
                return JSONResponse(
                    status_code=429,
                    content={"error": "Rate limit exceeded"},
                )
        except Exception:
            logger.warning("Redis rate limit check failed — allowing request", exc_info=True)
            # Fall through to allow the request

        return await call_next(request)
