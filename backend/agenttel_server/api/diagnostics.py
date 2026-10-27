"""Ingestion diagnostics endpoint.

Provides detailed information about telemetry ingestion status, per-service
activity, and storage backend health — useful for debugging onboarding
issues and monitoring data flow.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Query

from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.platform.ingest_keys import key_is_revoked
from agenttel_server.platform.ingest_stats import ingest_stats
from agenttel_server.platform.retention import retention_policy

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/ingestion", tags=["diagnostics"])
async def ingestion_diagnostics(
    hours: int = Query(default=24, ge=1, le=168, description="Lookback hours"),
) -> dict:
    """Return detailed ingestion diagnostics.

    Includes per-service last_seen timestamps, ingestion throughput,
    API key usage, and storage backend information.
    """
    # Per-service last_seen timestamps
    service_info: list[dict] = []
    try:
        services = await storage.list_services(sort_by="last_seen", sort_order="desc")
        for svc in services:
            service_info.append({
                "name": svc.name,
                "tier": svc.tier,
                "last_seen": svc.last_seen,
                "first_seen": svc.first_seen,
            })
    except Exception:
        logger.exception("Failed to list services for diagnostics")

    # Ingestion throughput stats
    stats = await ingest_stats.get_stats()

    # API key summary
    key_summary: list[dict] = []
    try:
        keys = await storage.list_ingest_keys()
        for k in keys:
            key_summary.append({
                "id": k.get("id", ""),
                "name": k.get("name", ""),
                "client_name": k.get("client_name", ""),
                "environment": k.get("environment", ""),
                "is_active": not key_is_revoked(k),
            })
    except Exception:
        logger.exception("Failed to list ingest keys for diagnostics")

    # Storage backend info and table sizes
    table_sizes: dict[str, int] = {}
    try:
        table_sizes = await retention_policy.get_table_sizes(storage.db)
    except Exception:
        logger.debug("Could not retrieve table sizes for diagnostics")

    return {
        "data": {
            "services": service_info,
            "services_count": len(service_info),
            "ingestion": stats,
            "api_keys": key_summary,
            "api_keys_count": len(key_summary),
            "storage": {
                "backend": settings.storage_backend,
                "table_sizes": table_sizes,
            },
            "lookback_hours": hours,
        },
        "error": None,
    }
