"""Service discovery and health endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from agenttel_server.api.response_models import ServiceReadinessResponse
from agenttel_server.api.schemas import ServiceDetailEnvelope, ServiceListResponse
from agenttel_server.data.query import query_engine
from agenttel_server.data.storage import storage
from agenttel_server.models.pagination import PaginatedResponse, PaginationMeta, PaginationParams

router = APIRouter()


@router.get(
    "",
    response_model=ServiceListResponse,
    summary="List discovered services",
    description="Return a paginated list of services discovered from telemetry. "
    "Supports filtering by tier and free-text search.",
)
async def list_services(
    tier: str | None = None,
    search: str | None = None,
    pagination: PaginationParams = Depends(),
) -> dict:
    total = await storage.count_services(tier=tier, search=search)
    services = await storage.list_services(
        tier=tier,
        search=search,
        limit=pagination.limit,
        offset=pagination.offset,
        sort_by=pagination.sort_by,
        sort_order=pagination.sort_order,
    )
    return PaginatedResponse(
        data=[s.model_dump() for s in services],
        meta=PaginationMeta(
            total=total,
            limit=pagination.limit,
            offset=pagination.offset,
            has_more=(pagination.offset + pagination.limit) < total,
        ),
    ).model_dump()


@router.get(
    "/{service_name}",
    response_model=ServiceDetailEnvelope,
    summary="Get service details",
    description="Return detailed information for a single service including "
    "computed health metrics and all discovered operations.",
)
async def get_service(service_name: str) -> dict:
    service = await storage.get_service(service_name)
    if service is None:
        raise HTTPException(status_code=404, detail=f"Service {service_name} not found")

    health = await query_engine.get_service_health(service_name)
    operations = await storage.get_operations(service_name)

    return {
        "data": {
            **service.model_dump(),
            "health": health,
            "operations": [op.model_dump() for op in operations],
        },
        "error": None,
    }


@router.get(
    "/{service_name}/readiness",
    response_model=ServiceReadinessResponse,
    summary="Get service coverage readiness",
    description="Return readiness score for a service based on SLO coverage, "
    "monitoring, alerting, and telemetry presence.",
)
async def get_service_readiness(service_name: str) -> dict:
    service = await storage.get_service(service_name)
    if service is None:
        raise HTTPException(status_code=404, detail=f"Service {service_name} not found")

    # Check SLO coverage
    slos = await storage.list_slos(service_name)
    has_slos = len(slos) > 0

    # Check monitoring / alert rules
    has_alerts = False
    try:
        rules = await storage.list_alert_rules(service_name=service_name)
        has_alerts = len(rules) > 0
    except Exception:
        pass

    # Check telemetry presence
    has_telemetry = service.last_seen is not None

    # Check for monitoring (baselines / metrics data)
    has_monitoring = False
    try:
        operations = await storage.get_operations(service_name)
        for op in operations:
            metrics = await storage.get_metrics(service_name, op.name)
            if metrics is not None:
                has_monitoring = True
                break
    except Exception:
        pass

    # Compute readiness score: each dimension contributes 0.25
    readiness = 0.0
    if has_slos:
        readiness += 0.25
    if has_monitoring:
        readiness += 0.25
    if has_alerts:
        readiness += 0.25
    if has_telemetry:
        readiness += 0.25

    return {
        "data": {
            "service_name": service_name,
            "readiness": round(readiness, 2),
            "has_slos": has_slos,
            "has_monitoring": has_monitoring,
            "has_alerts": has_alerts,
            "has_telemetry": has_telemetry,
        },
        "error": None,
    }
