"""Admin endpoints for platform operations."""

from __future__ import annotations

import contextlib
import logging
import time
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException

from agenttel_server.auth.dependencies import PLATFORM_TENANT, require_platform_admin
from agenttel_server.auth.models import UserResponse
from agenttel_server.data.storage import storage
from agenttel_server.middleware.rate_limit_tenant import tenant_limits
from agenttel_server.models.tenant import TenantRateLimit
from agenttel_server.platform import tenant_status

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/tenants", summary="List all tenants with usage summary")
async def admin_list_tenants(
    _user: UserResponse = Depends(require_platform_admin),
) -> dict:
    """Return all tenants with counts of users and services per tenant."""
    tenants = await storage.list_tenants()
    enriched = []
    for t in tenants:
        tenant_id = t["id"]
        # Count users for this tenant
        user_count = 0
        try:
            from agenttel_server.auth.storage import auth_storage
            all_users = await auth_storage.list_users()
            user_count = sum(1 for u in all_users if u.tenant_id == tenant_id)
        except Exception:
            pass

        # Count services for this tenant
        service_count = 0
        try:
            from agenttel_server.platform.context import get_tenant_id, set_tenant_id
            prev_tenant = get_tenant_id()
            set_tenant_id(tenant_id)
            try:
                service_count = await storage.count_services()
            finally:
                set_tenant_id(prev_tenant)
        except Exception:
            pass

        enriched.append({
            "id": t["id"],
            "name": t["name"],
            "slug": t["slug"],
            "rate_limit_rpm": t.get("rate_limit_rpm"),
            "is_active": t.get("is_active", True),
            "user_count": user_count,
            "service_count": service_count,
        })
    return {"data": enriched, "error": None}


@router.get("/stats", summary="Platform-wide statistics")
async def admin_stats(
    _user: UserResponse = Depends(require_platform_admin),
) -> dict:
    """Return aggregate platform statistics for the admin dashboard."""
    from agenttel_server.config import settings
    from agenttel_server.platform.redis_client import redis_client

    tenants = await storage.list_tenants()
    total_tenants = len(tenants)

    # Aggregate counts across tenants
    total_users = 0
    try:
        from agenttel_server.auth.storage import auth_storage
        all_users = await auth_storage.list_users()
        total_users = len(all_users) if all_users else 0
    except Exception:
        pass

    total_services = 0
    total_slos = 0
    total_incidents = 0
    try:
        from agenttel_server.platform.context import get_tenant_id, set_tenant_id
        prev_tenant = get_tenant_id()
        for t in tenants:
            set_tenant_id(t["id"])
            with contextlib.suppress(Exception):
                total_services += await storage.count_services()
            with contextlib.suppress(Exception):
                total_slos += await storage.count_slos()
            with contextlib.suppress(Exception):
                total_incidents += await storage.count_incidents()
        set_tenant_id(prev_tenant)
    except Exception:
        pass

    # Redis status
    redis_ok = await redis_client.answering() is True

    # Uptime
    from agenttel_server.main import _start_time
    uptime = time.monotonic() - _start_time

    return {
        "data": {
            "total_tenants": total_tenants,
            "total_users": total_users,
            "total_services": total_services,
            "total_slos": total_slos,
            "total_incidents": total_incidents,
            "storage_backend": settings.storage_backend,
            "redis_available": redis_ok,
            "uptime_seconds": round(uptime, 2),
        },
        "error": None,
    }


@router.post("/tenants/{tenant_id}/suspend", summary="Suspend a tenant")
async def suspend_tenant(
    tenant_id: str,
    _user: UserResponse = Depends(require_platform_admin),
) -> dict:
    """Set is_active=false for a tenant, blocking their access: sign-in, login tokens, API keys and ingest
    keys get 403, open sockets close and its agents stop (platform/tenant_status.py). The install's own
    tenant can't be suspended: its admins are the ones who resume a tenant."""
    if tenant_id == PLATFORM_TENANT:
        raise HTTPException(status_code=400, detail="The install's own tenant can't be suspended")
    tenant = await storage.get_tenant(tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")

    now = datetime.now(timezone.utc).isoformat()
    await storage.db.execute(
        "UPDATE tenants SET is_active = 0, updated_at = ? WHERE id = ?",
        (now, tenant_id),
    )
    await storage.db.commit()
    tenant_status.forget(tenant_id)

    updated = await storage.get_tenant(tenant_id)
    return {"data": updated, "error": None}


@router.post("/tenants/{tenant_id}/resume", summary="Resume a suspended tenant")
async def resume_tenant(
    tenant_id: str,
    _user: UserResponse = Depends(require_platform_admin),
) -> dict:
    """Set is_active=true for a tenant, restoring their access."""
    tenant = await storage.get_tenant(tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")

    now = datetime.now(timezone.utc).isoformat()
    await storage.db.execute(
        "UPDATE tenants SET is_active = 1, updated_at = ? WHERE id = ?",
        (now, tenant_id),
    )
    await storage.db.commit()
    tenant_status.forget(tenant_id)

    updated = await storage.get_tenant(tenant_id)
    return {"data": updated, "error": None}


@router.patch("/tenants/{tenant_id}/rate-limit", summary="Set a tenant's request rate limit")
async def set_rate_limit(
    tenant_id: str,
    body: TenantRateLimit,
    user: UserResponse = Depends(require_platform_admin),
) -> dict:
    """A tenant's own request rate limit for its signed-in users together; null goes back to the install's."""
    tenant = await storage.get_tenant(tenant_id)
    if tenant is None or not await storage.set_tenant_rate_limit(tenant_id, body.rate_limit_rpm):
        raise HTTPException(status_code=404, detail="Tenant not found")
    tenant_limits.forget(tenant_id)  # this process at once; the others within TENANT_LIMIT_TTL_SEC
    logger.info(
        "Tenant %s request rate limit: %s -> %s (by %s)",
        tenant_id, tenant.get("rate_limit_rpm"), body.rate_limit_rpm, user.id,
    )
    return {"data": await storage.get_tenant(tenant_id), "error": None}
