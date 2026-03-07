"""Tenant context middleware.

Sets the tenant_id in TenantContext for every request.  For authenticated
API endpoints the tenant comes from the JWT ``tid`` claim or user record.
For ingestion endpoints (``/v1/*``) it comes from the API key lookup.
Public endpoints (``/health/*``, ``/docs``, ``/openapi.json``) skip tenant
context.
"""

from __future__ import annotations

import logging

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

from app.platform.context import clear_tenant_id

logger = logging.getLogger(__name__)

# Paths that don't require tenant context
_PUBLIC_PATHS = frozenset({
    "/health", "/health/live", "/health/ready",
    "/docs", "/redoc", "/openapi.json",
})


class TenantContextMiddleware(BaseHTTPMiddleware):
    """Middleware that ensures tenant context is set and cleaned up.

    The actual tenant_id is set by auth dependencies (get_current_user)
    or ingest auth (verify_ingest_api_key).  This middleware just ensures
    the context is cleaned up after each request to prevent leaking between
    requests.
    """

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint,
    ) -> Response:
        # Clear any stale tenant context from previous request
        clear_tenant_id()

        try:
            response = await call_next(request)
            return response
        finally:
            # Always clean up context after request
            clear_tenant_id()
