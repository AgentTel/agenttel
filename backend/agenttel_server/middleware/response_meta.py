"""Response meta middleware — injects request_id and timestamp into API responses.

Every JSON response body that contains a top-level ``data`` key (i.e., looks
like the standard API envelope) will have its ``meta`` object enriched with:

- ``request_id``: The correlation ID for this request (from CorrelationIdMiddleware).
- ``timestamp``: ISO 8601 UTC timestamp of when the response was generated.

Existing ``meta`` fields (e.g., pagination) are preserved and merged.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse

from agenttel_server.middleware.correlation import get_request_id


class ResponseMetaMiddleware(BaseHTTPMiddleware):
    """Enrich JSON API responses with ``meta.request_id`` and ``meta.timestamp``."""

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        response = await call_next(request)

        # Only process JSON responses for /api paths (skip health probes,
        # WebSocket upgrades, streaming responses, and non-JSON content).
        content_type = response.headers.get("content-type", "")
        if not content_type.startswith("application/json"):
            return response
        if not request.url.path.startswith("/api"):
            return response

        # Read the response body.  For StreamingResponse we must consume the
        # body iterator; for regular Response subclasses we can read .body.
        body_bytes: bytes
        if isinstance(response, StreamingResponse):
            chunks: list[bytes] = []
            async for chunk in response.body_iterator:  # type: ignore[union-attr]
                if isinstance(chunk, str):
                    chunks.append(chunk.encode("utf-8"))
                else:
                    chunks.append(chunk)
            body_bytes = b"".join(chunks)
        elif hasattr(response, "body"):
            body_bytes = response.body
        else:
            return response

        # Attempt to parse and enrich the JSON body
        try:
            data = json.loads(body_bytes)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return response

        if not isinstance(data, dict) or "data" not in data:
            return response

        # Build the meta injection
        request_id = get_request_id() or ""
        timestamp = datetime.now(timezone.utc).isoformat()

        existing_meta = data.get("meta")
        if isinstance(existing_meta, dict):
            existing_meta["request_id"] = request_id
            existing_meta["timestamp"] = timestamp
        else:
            data["meta"] = {"request_id": request_id, "timestamp": timestamp}

        new_body = json.dumps(data, default=str).encode("utf-8")

        # Build a fresh response preserving status code and headers
        new_response = Response(
            content=new_body,
            status_code=response.status_code,
            media_type="application/json",
        )
        # Copy relevant headers (skip content-length as it will be recalculated)
        for key, value in response.headers.items():
            lower = key.lower()
            if lower not in ("content-length", "content-type"):
                new_response.headers[key] = value

        return new_response
