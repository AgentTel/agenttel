"""Onboarding verification endpoints.

Provides a telemetry verification checklist that the frontend polls during
the onboarding wizard to confirm that data is flowing correctly.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter

from agenttel_server.data.storage import storage
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.ingest_stats import ingest_stats

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/verify-telemetry", tags=["onboarding"])
async def verify_telemetry() -> dict:
    """Return an onboarding checklist showing data-flow progress.

    Checks:
    - API key created
    - Telemetry received (spans/metrics/logs > 0)
    - Services discovered
    - SLOs proposed
    """
    tenant_id = get_tenant_id()

    # Check if any ingest keys exist for this tenant
    api_key_created = False
    try:
        keys = await storage.list_ingest_keys()
        api_key_created = len(keys) > 0
    except Exception:
        pass

    # Check ingestion stats
    stats = await ingest_stats.get_stats()
    spans_total = stats.get("spans", {}).get("total", 0)
    metrics_total = stats.get("metrics", {}).get("total", 0)
    logs_total = stats.get("logs", {}).get("total", 0)
    telemetry_received = (spans_total + metrics_total + logs_total) > 0

    # Check discovered services
    services: list = []
    services_count = 0
    try:
        services = await storage.list_services(limit=10)
        services_count = await storage.count_services()
    except Exception:
        pass

    service_names = [s.name for s in services]
    services_discovered = services_count > 0

    # Check SLO proposals
    slos_proposed = False
    slo_count = 0
    try:
        proposals = await storage.list_proposals()
        slos_proposed = len(proposals) > 0
        slos = await storage.list_slos()
        slo_count = len(slos)
    except Exception:
        pass

    all_steps_complete = all([
        api_key_created,
        telemetry_received,
        services_discovered,
        slos_proposed or slo_count > 0,
    ])

    return {
        "data": {
            "checklist": {
                "api_key_created": api_key_created,
                "telemetry_received": telemetry_received,
                "services_discovered": services_discovered,
                "slos_proposed": slos_proposed,
            },
            "services_count": services_count,
            "service_names": service_names,
            "ingestion": {
                "spans_total": spans_total,
                "metrics_total": metrics_total,
                "logs_total": logs_total,
            },
            "all_steps_complete": all_steps_complete,
            "tenant_id": tenant_id,
        },
        "error": None,
    }
