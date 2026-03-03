"""Service discovery and health endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from app.api.schemas import ServiceDetailEnvelope, ServiceListResponse
from app.data.query import query_engine
from app.data.storage import storage
from app.models.pagination import PaginatedResponse, PaginationMeta, PaginationParams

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
