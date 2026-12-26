"""Service discovery and health endpoints.

Every service carries its summary over the requested range (``from``/``to``, or
``window``; default the last hour): status, status_since, request rate, error rate,
p50/p99 and health, from ``platform/service_summary.py``, the same function Topology
and the Report read, so the pages agree.

A selection of a service chart's bars drills down through ``/breakdown`` and ``/requests``
(``platform/service_drill.py``), with the pin the chart's ``meta`` gave.
"""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query

from agenttel_server.api.response_models import ServiceReadinessResponse
from agenttel_server.api.schemas import (
    ServiceBreakdownEnvelope,
    ServiceDetailEnvelope,
    ServiceListResponse,
    ServiceRequestsEnvelope,
    ServiceStatusHistoryEnvelope,
)
from agenttel_server.api.telemetry_errors import STORE_NOT_ANSWERING
from agenttel_server.api.time_range import requested_range
from agenttel_server.data.query import query_engine
from agenttel_server.data.storage import storage
from agenttel_server.models.drill import RequestMatch, ServiceRank
from agenttel_server.models.metrics import TimeseriesSource
from agenttel_server.models.pagination import PaginatedResponse, PaginationMeta, PaginationParams
from agenttel_server.models.service import Service
from agenttel_server.models.telemetry_store import SpanOrder
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.drill import REQUEST_PAGE, Pin, more_listed, parse_pin
from agenttel_server.platform.metrics import chart_operation
from agenttel_server.platform.service_drill import service_breakdown, service_requests
from agenttel_server.platform.service_summary import status_history, summarize_services
from agenttel_server.platform.telemetry_store import TelemetryStoreUnavailableError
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
            "operations": [{**op.model_dump(), "is_entry": op.is_entry} for op in operations],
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
    except TelemetryStoreUnavailableError:  # a query limit is its own 422 (api/telemetry_errors.py)
        raise HTTPException(status_code=503, detail=STORE_NOT_ANSWERING) from None
    return {"data": history.model_dump(by_alias=True), "error": None}


# ── Drill-down: a selection of a service chart's bars ──


async def _pinned(
    service_name: str, from_: str, to: str, step: int, resolution: int, as_of: str, source: TimeseriesSource,
    now: datetime,
) -> tuple[Service, Pin]:
    """The service and the pin a drill into one of its charts sends: 404 for a service this tenant hasn't,
    422 for a chart drawn from metric points, which have no spans to break down, and for a pin no chart
    sent or one out of date (``parse_pin``)."""
    service = await storage.get_service(service_name)
    if service is None:
        raise HTTPException(status_code=404, detail=f"Service {service_name} not found")
    if source == "metric_points":
        raise HTTPException(
            status_code=422, detail="This chart is drawn from metric points: there are no spans to break down",
        )
    return service, parse_pin(from_, to, step, resolution, as_of, now=now)


_FROM = "The first selected bucket's start, as the chart's meta gave it"
_TO = "The last selected bucket's end: its start + step, never past the chart's meta.to"
_STEP = "The chart's meta.step_seconds"
_RESOLUTION = "The chart's meta.resolution_seconds: 60 or 3600"
_AS_OF = "The chart's meta.as_of, as it gave it"
_SOURCE = "The chart's meta.source: metric_points is a 422"
_OPERATION = (
    "The chart's operation; empty or `all` is the whole service, as the chart reads them, and so is none"
)
_ROW = (
    "A named row of the whole service's By operation, with no `operation`: its requests as that row counts them, "
    "by the service's rule (its entry spans, for a service that serves requests), not the operation's own. 422 "
    "for one the selection's By operation doesn't name (ranked by errors for match=errors, else by requests)"
)


@router.get(
    "/{service_name}/breakdown",
    response_model=ServiceBreakdownEnvelope,
    summary="Break down a selection of a service chart's bars",
    description="What the selected bars of a service chart (Requests, Errors or Latency) counted, and how "
    "it splits, from one read of the chart's rollups planned as the chart's was, the service's (or "
    "`operation`'s) requests counted as the charts and its SLOs count them: its entry spans (SERVER, CONSUMER "
    "and unknown-kind spans, and INTERNAL roots) when it has a SERVER, CONSUMER or unknown-kind span, else "
    "every span. The query is the pin, from the clicked "
    "chart's `meta`: `from` (the first selected bucket's start), `to` (the last one's end, never past "
    "`meta.to`), `step`, `resolution` and `as_of`; `source` is the chart's, and `metric_points` is a 422. "
    "`figures` are the selected bars added up: for one bucket, `error_rate`, `throughput_rpm`, "
    "`latency_p50_ms` and `latency_p99_ms` are each chart's value there, the last bucket's too. Over more, "
    "`throughput_rpm` is the mean rate, total / (buckets x step minutes), and the percentiles are the "
    "merged histogram's. `over_p99` counts the requests above the p99's histogram bucket: what GET "
    "/requests?match=slow lists. `by_time` has at most 60 bars that add up to the requests and errors, "
    "each read as the charts read a bucket and `bar_seconds` wide: a minute, 5 or 15 minutes, an hour, 6 "
    "hours, a day or whole days, chosen as on an SLO's breakdown (the smallest no finer than the chart's "
    "resolution that keeps them to 60, or a wider one on a step that isn't one of those); `anchored` is "
    "`epoch` when that width divides the chart's step, else `from` (a drag of more than 60 buckets, or "
    "such a step, as a chart asked with no resolution can have), whose bars start at the selection's start. "
    "`operations` has the top 50 by `rank` (`errors` for the Errors chart, `total` for Requests and "
    "Latency), ties by name, and the rest in `others`; rows and others add up to the figures. "
    "`in_progress`: the last bucket was still filling at `as_of`; `settling`: it closed under 5 minutes "
    "before. `traces` says which stored traces a request list can still read, and why it starts late "
    "(`cut_by`), as on an SLO's breakdown; `activity_from` where the audit log starts when that's after "
    "`from`. 404 for a service this tenant hasn't; 422 for a chart "
    "drawn from metric points, a pin no chart sent or one planned over an hour ago (\"the chart is out of "
    "date\": load it again), or a read too costly for the telemetry store; 503 when it can't answer.",
    responses={
        404: {"description": "No such service"},
        422: {"description": "A chart from metric points, a pin no chart sent or out of date, or a read too costly"},
        503: {"description": STORE_NOT_ANSWERING},
    },
)
async def get_service_breakdown(
    service_name: str,
    from_: str = Query(..., alias="from", description=_FROM),
    to: str = Query(..., description=_TO),
    step: int = Query(..., description=_STEP),
    resolution: int = Query(..., description=_RESOLUTION),
    as_of: str = Query(..., description=_AS_OF),
    rank: ServiceRank = Query(..., description="errors for the Errors chart; total for Requests and Latency"),
    operation: str | None = Query(None, description=_OPERATION),
    source: TimeseriesSource = Query("spans", description=_SOURCE),
) -> dict:
    now = datetime.now(timezone.utc)
    service, pin = await _pinned(service_name, from_, to, step, resolution, as_of, source, now)
    breakdown = await service_breakdown(
        get_tenant_id(), service.name, pin, rank=rank, now=now, operation=chart_operation(operation),
    )
    return {
        "data": breakdown.model_dump(by_alias=True),
        "error": None,
        "meta": {"timestamp": datetime.now(timezone.utc).isoformat()},
    }


@router.get(
    "/{service_name}/requests",
    response_model=ServiceRequestsEnvelope,
    summary="List the stored requests behind a selection of a service chart's bars",
    description="The requests the selected bars of a service chart count, from the stored traces, the "
    "service's (or `operation`'s, or one By operation `row`'s) as the charts count them, entry spans only "
    "for a key that serves requests: `match=errors` the failed ones "
    "(the Errors chart), `slow` those slower than the top of the selection's p99 histogram bucket "
    "(Latency), `all` every one (Requests). Slowest first for `slow`, newest first otherwise (`order` to "
    "choose); `limit` of them, 20, 40, 60, 80 or 100. The query is the pin, as GET /breakdown takes it. "
    "`matched` is what the bars count of them, read again for the coverage check: the panel's \"of N\" is "
    "the breakdown's `figures.errors`, `over_p99` or `total`, or a `row`'s `errors` or `total`. `stored`, `traces`, `limited_by` and "
    "`meta.has_more` are as on an SLO's GET /bad-requests; `groups` is always null. `traces_link` holds "
    "the Traces page's parameters for the same population, from where the list reads to where it stops, "
    "never past `as_of` (tab `errors`, "
    "`slow` with `min_duration` at full precision, or `all`, which names no operation: the all tab keeps "
    "none), and `entry` `served` when the list holds entry spans only. 404 for a service this tenant "
    "hasn't; 422 for a chart drawn from metric points, a pin no chart sent or one out of date, a `limit`, "
    "`match` or `order` it doesn't take, a `row` with an `operation` or one By operation doesn't name, or a "
    "read too costly for the telemetry store; 429 with Retry-After when the tenant's reads of stored "
    "traces are all taken; 503 when the telemetry store can't answer.",
    responses={
        404: {"description": "No such service"},
        422: {"description": "A chart from metric points, a bad pin, a page it doesn't have, or a read too costly"},
        429: {"description": "Too many reads of stored traces at once for this tenant; try again after Retry-After"},
        503: {"description": STORE_NOT_ANSWERING},
    },
)
async def get_service_requests(
    service_name: str,
    from_: str = Query(..., alias="from", description=_FROM),
    to: str = Query(..., description=_TO),
    step: int = Query(..., description=_STEP),
    resolution: int = Query(..., description=_RESOLUTION),
    as_of: str = Query(..., description=_AS_OF),
    match: RequestMatch = Query(..., description="errors (the Errors chart), slow (Latency) or all (Requests)"),
    operation: str | None = Query(None, description=_OPERATION),
    row: str | None = Query(None, description=_ROW),
    order: SpanOrder | None = Query(None, description="newest or slowest; slowest for match=slow, else newest"),
    limit: int = Query(REQUEST_PAGE, description="20, 40, 60, 80 or 100: Show 20 more adds 20"),
    source: TimeseriesSource = Query("spans", description=_SOURCE),
) -> dict:
    now = datetime.now(timezone.utc)
    service, pin = await _pinned(service_name, from_, to, step, resolution, as_of, source, now)
    page = await service_requests(
        get_tenant_id(), service.name, pin, match=match, now=now, operation=chart_operation(operation), row=row,
        order=order, limit=limit,
    )
    return {
        "data": page.model_dump(by_alias=True),
        "error": None,
        "meta": {
            "limit": limit,
            "has_more": more_listed(page.stored, len(page.spans), limit),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        },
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
