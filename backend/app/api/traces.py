"""Traces API endpoints for APM span data."""

from __future__ import annotations

import logging

from fastapi import APIRouter, Query

from app.data.storage import storage

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/traces", tags=["traces"])


@router.get("")
async def list_traces(
    service_name: str | None = Query(None),
    since: str | None = Query(None),
    limit: int = Query(50, ge=1, le=500),
):
    """List recent traces with optional filters."""
    traces = await storage.list_traces(
        service_name=service_name, since=since, limit=limit,
    )
    return {"data": traces, "error": None}


@router.get("/slow")
async def list_slow_traces(
    service_name: str | None = Query(None),
    min_duration_ms: float = Query(1000.0, ge=0),
    limit: int = Query(20, ge=1, le=100),
):
    """List slow traces exceeding duration threshold."""
    traces = await storage.get_slow_traces(
        service_name=service_name, min_duration_ms=min_duration_ms, limit=limit,
    )
    return {"data": traces, "error": None}


@router.get("/errors")
async def list_error_traces(
    service_name: str | None = Query(None),
    limit: int = Query(20, ge=1, le=100),
):
    """List traces with error spans."""
    traces = await storage.get_error_traces(
        service_name=service_name, limit=limit,
    )
    return {"data": traces, "error": None}


@router.get("/{trace_id}")
async def get_trace(trace_id: str):
    """Get all spans for a trace (waterfall data)."""
    spans = await storage.get_trace(trace_id)
    if not spans:
        return {"data": None, "error": "Trace not found"}

    # Compute trace-level summary
    total_duration = max((s.get("duration_ms", 0) for s in spans), default=0)
    services = list({s["service_name"] for s in spans})
    has_errors = any(s.get("status_code") == 2 for s in spans)

    return {
        "data": {
            "trace_id": trace_id,
            "spans": spans,
            "summary": {
                "span_count": len(spans),
                "total_duration_ms": total_duration,
                "services": services,
                "has_errors": has_errors,
            },
        },
        "error": None,
    }
