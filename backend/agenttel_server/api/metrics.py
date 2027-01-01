"""Metrics API endpoints — current values, time-series, rollups, dashboard."""

from __future__ import annotations

import logging
from datetime import datetime

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse

from agenttel_server.api.response_models import (
    MetricsCurrentResponse,
    MetricsRollupResponse,
    MetricsSummaryResponse,
    TimeseriesResponse,
)
from agenttel_server.core.metrics import RESOLUTION_SECONDS, metrics_aggregator
from agenttel_server.data.storage import storage

logger = logging.getLogger(__name__)

router = APIRouter()


# --- Static / less-specific routes first to avoid path-parameter conflicts ---


@router.post(
    "/rollup",
    response_model=MetricsRollupResponse,
    summary="Trigger metrics rollup (gone)",
    description="Rollups are computed by the telemetry store as data arrives; "
    "there is nothing to trigger. Kept so old clients get a clear answer.",
    status_code=410,
)
async def trigger_rollup() -> JSONResponse:
    """Gone: the telemetry store keeps its own rollups."""
    return JSONResponse(
        status_code=410,
        content={"data": None, "error": "Rollups are computed by the telemetry store; nothing to trigger"},
    )


@router.get(
    "/{service_name}/summary",
    response_model=MetricsSummaryResponse,
    summary="Get dashboard summary",
    description="Return last-hour aggregated stats for all operations in a service. "
    "Designed for dashboard widgets.",
)
async def get_dashboard_summary(service_name: str) -> dict:
    """Return last-hour aggregated stats for all operations in a service."""
    summary = await metrics_aggregator.query_dashboard_summary(service_name)
    return {"data": summary, "error": None}


# --- More specific path routes ---


@router.get(
    "/{service_name}/timeseries",
    response_model=TimeseriesResponse,
    summary="Query time-series data",
    description="Query time-series metric data for a specific service. "
    "Supports both raw data points and pre-aggregated rollups. "
    "Operation name is a query param to avoid URL path issues with slashes. "
    "`meta` is the plan the points were read with: `as_of` (the now it planned against), `from` "
    "(the first bucket's start), `to` (the asked end, or `as_of` for an end still to come, as from a "
    "browser's clock ahead of the server's), `step_seconds`, `resolution_seconds` (60, "
    "or 3600 for a range starting over 7 days ago), `settle_seconds` (how long a closed bucket can "
    "still take late spans: 300) and `source`: `spans` for points counted from "
    "spans, `metric_points` for OTLP metric points, a service's Kubernetes and container metrics among them (a "
    "service with no spans in the range, or a metric spans don't answer). A drill-down into a span chart sends the plan back.",
)
async def get_timeseries(
    service_name: str,
    metric: str = Query(..., description="Metric name, e.g. error_rate"),
    start: str = Query(..., description="ISO-8601 start timestamp"),
    end: str = Query(..., description="ISO-8601 end timestamp"),
    operation: str = Query("", description="Operation name, e.g. GET /api/users"),
    resolution: str | None = Query(
        None, description="Rollup resolution: 1m, 5m, 1h, 1d"
    ),
) -> dict:
    """Query time-series data — raw data points or pre-aggregated rollups."""
    try:
        start_dt = datetime.fromisoformat(start)
        end_dt = datetime.fromisoformat(end)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid date format: {exc}") from exc

    if resolution and resolution not in RESOLUTION_SECONDS:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid resolution '{resolution}'. Choose from: {list(RESOLUTION_SECONDS)}",
        )

    timeseries = await metrics_aggregator.query_timeseries(
        service_name, operation, metric,
        start_dt, end_dt, resolution,
    )
    return {"data": timeseries.points, "error": None, "meta": timeseries.meta.model_dump(by_alias=True)}


@router.get(
    "/{service_name}/{operation_name:path}",  # most operation names have a "/" in them
    response_model=MetricsCurrentResponse,
    summary="Get current metrics",
    description="Return the latest snapshot metrics for a given service/operation "
    "including latency percentiles, error rate, and throughput.",
)
async def get_current_metrics(service_name: str, operation_name: str) -> dict:
    """Return the latest snapshot metrics for a given service/operation."""
    metrics = await storage.get_metrics(service_name, operation_name)
    if metrics is None:
        raise HTTPException(
            status_code=404,
            detail=f"No metrics for {service_name}/{operation_name}",
        )
    return {"data": metrics, "error": None}
