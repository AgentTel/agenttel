"""Tenant context middleware.

Sets the tenant_id in TenantContext for every request.  For authenticated
API endpoints the tenant comes from the JWT ``tid`` claim or user record.
For ingestion endpoints (``/v1/*``) it comes from the API key lookup.
Public endpoints (``/health/*``, ``/docs``, ``/openapi.json``) skip tenant
context.

Test override: when ``settings.auth_enabled`` is ``False`` (dev/test) and
the request carries an ``X-Test-Tenant`` header, the tenant_id is set to
that value here. This is what enables per-test tenant isolation in the
test suite — each test sends its own ``test_<random>`` tenant id and
every endpoint sees that tenant regardless of which router it lives on.
"""

from __future__ import annotations

import logging

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

from agenttel_server.platform.context import clear_tenant_id, set_tenant_id

logger = logging.getLogger(__name__)

# Paths that don't require tenant context
_PUBLIC_PATHS = frozenset({
    "/health", "/health/live", "/health/ready",
    "/docs", "/redoc", "/openapi.json",
})


class TenantContextMiddleware(BaseHTTPMiddleware):
    """Middleware that ensures tenant context is set and cleaned up.

    For production traffic, the actual tenant_id is set later by auth
    dependencies (``get_current_user``) or ingest auth
    (``verify_ingest_api_key``); this middleware only clears stale context.

    For test traffic (when ``auth_enabled`` is ``False``), this middleware
    additionally reads the ``X-Test-Tenant`` header and sets the tenant_id
    immediately, so that endpoints which do not depend on the auth
    dependency (e.g. ``/api/health/*``, ``/api/admin/*``) still see the
    test's tenant. The header is honored only when auth is disabled, so
    production deployments cannot use it to spoof a tenant.
    """

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint,
    ) -> Response:
        # Clear any stale tenant context from previous request
        clear_tenant_id()

        # Test override (auth-disabled mode only): allow per-request tenant
        # selection via X-Test-Tenant header. Used by the test suite for
        # per-test tenant isolation.
        from agenttel_server.config import settings
        if not settings.auth_enabled:
            test_tenant = request.headers.get("x-test-tenant")
            if test_tenant:
                set_tenant_id(test_tenant)

        try:
            response = await call_next(request)
            return response
        finally:
            # Always clean up context after request
            clear_tenant_id()
