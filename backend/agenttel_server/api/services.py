"""Service discovery and health endpoints.

Every service carries its summary over the requested range (``from``/``to``, or
``window``; default the last hour): status, status_since, request rate, error rate,
p50/p99 and health, from ``platform/service_summary.py``, the same function Topology
and the Report read, so the pages agree.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query

from agenttel_server.api.response_models import ServiceReadinessResponse
from agenttel_server.api.schemas import (
    ServiceDetailEnvelope,
    ServiceListResponse,
    ServiceStatusHistoryEnvelope,
)
from agenttel_server.api.time_range import requested_range
from agenttel_server.data.query import query_engine
from agenttel_server.data.storage import storage
from agenttel_server.models.pagination import PaginatedResponse, PaginationMeta, PaginationParams
from agenttel_server.platform.service_summary import status_history, summarize_services
from agenttel_server.platform.telemetry_store import (
    TelemetryQueryLimitError,
    TelemetryStoreUnavailableError,
)
from agenttel_server.platform.time_range import TimeRange

router = APIRouter()


@router.get(
    "",
    response_model=ServiceListResponse,
    summary="List discovered services",
    description="Return a paginated list of services discovered from telemetry, each with its "
    "summary over the range (from/to or window, default the last hour). "
    "Supports filtering by tier and free-text search.",
)
async def list_services(
    tier: str | None = None,
    search: str | None = None,
    pagination: PaginationParams = Depends(),
    time_range: TimeRange = Depends(requested_range),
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
    summaries = await summarize_services(services, time_range)
    return PaginatedResponse(
        data=[{**s.model_dump(), **summaries[s.name].model_dump(by_alias=True)} for s in services],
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
    description="Return detailed information for a single service including its summary "
    "over the range (from/to or window, default the last hour), computed health metrics "
    "and all discovered operations.",
)
async def get_service(service_name: str, time_range: TimeRange = Depends(requested_range)) -> dict:
    service = await storage.get_service(service_name)
    if service is None:
        raise HTTPException(status_code=404, detail=f"Service {service_name} not found")

    summary = (await summarize_services([service], time_range))[service.name]
    # The health block reads the summary too, so the page has one reading of the service.
    health = {
        **await query_engine.get_service_health(service_name),
        "status": summary.status,
        "avg_error_rate": summary.error_rate,
        "max_p99_ms": summary.p99_ms,
    }
    operations = await storage.get_operations(service_name)

    return {
        "data": {
            **service.model_dump(),
            **summary.model_dump(by_alias=True),
            "health": health,
            "operations": [op.model_dump() for op in operations],
        },
        "error": None,
    }


@router.get(
    "/{service_name}/status-history",
    response_model=ServiceStatusHistoryEnvelope,
    summary="Get a service's status history",
    description="The service's status over the range (from/to or window, default the last hour) "
    "in about `slices` slices: each slice's status is the worst of its SLOs' statuses in it "
    "(burn up to 1x healthy, up to 10x at_risk, above breached; no requests no_data; "
    "warming_up in an SLO's first 24 h of history; no_slo before the first SLO existed), "
    "plus the share of the range spent in each status. A slice's `slo_ids` are the SLOs at its "
    "status, fastest burn first; `start` and `end` are clipped to the range, `bucket_start` and "
    "`bucket_end` are the store's bucket. `as_of`, `step_seconds` and `resolution_seconds` are "
    "the plan the slices were read with.",
)
async def get_service_status_history(
    service_name: str,
    time_range: TimeRange = Depends(requested_range),
    slices: int = Query(60, ge=10, le=200, description="How many slices to split the range into"),
) -> dict:
    service = await storage.get_service(service_name)
    if service is None:
        raise HTTPException(status_code=404, detail=f"Service {service_name} not found")
    try:
        history = await status_history(service, time_range, slices)
    except (TelemetryStoreUnavailableError, TelemetryQueryLimitError):
        raise HTTPException(status_code=503, detail="Telemetry store unavailable") from None
    return {"data": history.model_dump(by_alias=True), "error": None}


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
