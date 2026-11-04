"""Ingestion statistics API endpoints.

Provides global platform stats and per-tenant usage counters.

    GET /api/ingest/stats/tenant/{tenant_id}[/monthly|/history]
        the caller's own tenant ──▶ 200
        the platform admin ───────▶ 200, any tenant
        anyone else ──────────────▶ 403 forbidden_role
    GET /api/ingest/stats: every tenant's numbers ──▶ the platform admin only
"""

from __future__ import annotations

import re

from fastapi import APIRouter, Depends, HTTPException, Query

from agenttel_server.auth.dependencies import (
    get_current_user,
    is_platform_admin,
    require_platform_admin,
)
from agenttel_server.auth.errors import ForbiddenRole
from agenttel_server.auth.models import UserResponse
from agenttel_server.data.storage import storage
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.ingest_stats import ingest_stats
from agenttel_server.platform.retention import retention_policy

router = APIRouter(prefix="/api/ingest", tags=["ingest"])

_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_DAY_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$")


async def _own_tenant_or_platform_admin(
    tenant_id: str, user: UserResponse = Depends(get_current_user),
) -> None:
    """A tenant's usage is its own users' to read, and the platform admin's; not another tenant's."""
    if tenant_id != get_tenant_id() and not is_platform_admin(user):
        raise ForbiddenRole("Requires role: platform admin")


@router.get(
    "/stats",
    summary="Ingestion statistics",
    description="Returns span/metric/log ingestion throughput, error rates, and data retention info, "
    "across every tenant. The platform admin only.",
    dependencies=[Depends(require_platform_admin)],
)
async def get_ingest_stats() -> dict:
    """Return current global ingestion statistics and table sizes."""
    stats = await ingest_stats.get_stats()

    # Add table size info for monitoring
    try:
        table_sizes = await retention_policy.get_table_sizes(storage.db)
        stats["storage"] = {
            "table_row_counts": table_sizes,
        }
    except Exception:
        stats["storage"] = {"table_row_counts": {}}

    return {"data": stats, "error": None}


@router.get(
    "/stats/tenant/{tenant_id}",
    dependencies=[Depends(_own_tenant_or_platform_admin)],
    summary="Per-tenant ingestion statistics",
    description="Returns all-time and current-month ingestion volumes for a tenant: "
    "the caller's own, or any tenant's for the platform admin.",
)
async def get_tenant_ingest_stats(tenant_id: str) -> dict:
    """Return ingestion statistics for a specific tenant."""
    stats = await ingest_stats.get_tenant_stats(tenant_id)
    return {"data": stats, "error": None}


@router.get(
    "/stats/tenant/{tenant_id}/monthly",
    dependencies=[Depends(_own_tenant_or_platform_admin)],
    summary="Per-tenant monthly ingestion statistics",
    description="Returns ingestion volumes for a tenant in a specific month (YYYY-MM): "
    "the caller's own, or any tenant's for the platform admin.",
)
async def get_tenant_monthly_ingest_stats(
    tenant_id: str,
    month: str = Query(..., description="Calendar month in YYYY-MM format"),
) -> dict:
    """Return ingestion statistics for a tenant in a specific month."""
    if not _MONTH_RE.match(month):
        raise HTTPException(status_code=400, detail="month must be in YYYY-MM format")
    stats = await ingest_stats.get_tenant_monthly_stats(tenant_id, month)
    return {"data": stats, "error": None}


@router.get(
    "/stats/tenant/{tenant_id}/history",
    dependencies=[Depends(_own_tenant_or_platform_admin)],
    summary="Per-tenant durable ingestion history",
    description=(
        "Returns durable per-day ingestion counters from Postgres. "
        "Unlike /stats/tenant/{id}, this survives Redis restarts and "
        "is the durable record of a tenant's usage. The caller's own "
        "tenant, or any tenant's for the platform admin."
    ),
)
async def get_tenant_ingest_history(
    tenant_id: str,
    start: str | None = Query(None, description="Inclusive start day (YYYY-MM-DD)"),
    end: str | None = Query(None, description="Inclusive end day (YYYY-MM-DD)"),
) -> dict:
    """Return durable daily ingestion counters for a tenant."""
    if start is not None and not _DAY_RE.match(start):
        raise HTTPException(status_code=400, detail="start must be in YYYY-MM-DD format")
    if end is not None and not _DAY_RE.match(end):
        raise HTTPException(status_code=400, detail="end must be in YYYY-MM-DD format")

    totals = await storage.get_ingest_usage_totals(tenant_id, start_day=start, end_day=end)
    daily = await storage.get_ingest_usage_daily(tenant_id, start_day=start, end_day=end)
    return {
        "data": {
            "tenant_id": tenant_id,
            "range": {"start": start, "end": end},
            "totals": totals,
            "daily": daily,
        },
        "error": None,
    }
