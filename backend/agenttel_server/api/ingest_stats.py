"""Ingestion statistics API endpoints.

"""
import re

_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_DAY_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$")

    """Return current global ingestion statistics and table sizes."""


@router.get(
    "/stats/tenant/{tenant_id}",
    summary="Per-tenant ingestion statistics",
)
async def get_tenant_ingest_stats(tenant_id: str) -> dict:
    """Return ingestion statistics for a specific tenant."""
    stats = await ingest_stats.get_tenant_stats(tenant_id)
    return {"data": stats, "error": None}


@router.get(
    "/stats/tenant/{tenant_id}/monthly",
    summary="Per-tenant monthly ingestion statistics",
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
    summary="Per-tenant durable ingestion history",
    description=(
        "Returns durable per-day ingestion counters from Postgres. "
        "Unlike /stats/tenant/{id}, this survives Redis restarts and "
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
