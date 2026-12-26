"""Whether a tenant is suspended (``tenants.is_active = 0``), read at most every TTL_SECONDS per process.

A platform admin suspends a tenant (POST /api/admin/tenants/{id}/suspend). While it is:

    sign-in (api/auth.py login) ─────────────────────▶ 403
    a login token or user API key (get_current_user) ▶ 403
    an ingest key (verify_ingest_api_key) ───────────▶ 403
    an open /ws/events socket ───────────────────────▶ closed at its next check
    its agents ──────────────────────────────────────▶ not run (list_active_tenant_ids)

Resuming it lifts all of these. The process that suspends or resumes forgets its cached answer at once;
another process reads the change within TTL_SECONDS. A tenant with no row (one the install never
recorded) is active. A read that fails keeps the last answer for that tenant, and with none raises.
"""

from __future__ import annotations

import logging
import time

from agenttel_server.platform.storage import storage

logger = logging.getLogger(__name__)

TTL_SECONDS = 10.0

_cached: dict[str, tuple[float, bool]] = {}  # tenant -> (read at, suspended)


async def is_suspended(tenant_id: str) -> bool:
    cached = _cached.get(tenant_id)
    if cached is not None and time.monotonic() - cached[0] < TTL_SECONDS:
        return cached[1]
    try:
        tenant = await storage.get_tenant(tenant_id)
    except Exception:
        if cached is None:
            raise
        logger.warning("Couldn't read whether tenant %s is suspended; using the last answer", tenant_id, exc_info=True)
        return cached[1]
    suspended = tenant is not None and not tenant.get("is_active", 1)
    _cached[tenant_id] = (time.monotonic(), suspended)
    return suspended


def forget(tenant_id: str) -> None:
    """Read the tenant's flag afresh at its next request."""
    _cached.pop(tenant_id, None)


def clear() -> None:
    _cached.clear()
