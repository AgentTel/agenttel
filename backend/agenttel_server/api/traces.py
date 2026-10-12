"""Traces API endpoints for APM span data."""

from __future__ import annotations

import logging

from fastapi import APIRouter, Query

from agenttel_server.api.response_models import (
    SpanDetailResponse,
    TraceDetailResponse,
    TraceListResponse,
)
from agenttel_server.data.storage import storage

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/traces", tags=["traces"])


def _build_call_chain(spans: list[dict]) -> list[str]:
    """Build an ordered service call chain from span parent relationships.

    Walks the span tree from root(s) downward, producing a list of distinct
    services in the order they are first encountered (breadth-first).
    """
    by_id: dict[str, dict] = {}
    children: dict[str, list[str]] = {}
    root_ids: list[str] = []

    for s in spans:
        sid = s.get("span_id") or s.get("id", "")
        by_id[sid] = s
        pid = s.get("parent_span_id")
        if pid and pid in {sp.get("span_id") or sp.get("id", "") for sp in spans}:
            children.setdefault(pid, []).append(sid)
        else:
            root_ids.append(sid)

    # Sort children by start_time so the chain reflects temporal order
    for pid in children:
        children[pid].sort(
            key=lambda cid: by_id[cid].get("start_time", ""),
        )

    # BFS to get service order
    seen: set[str] = set()
    chain: list[str] = []
    queue = list(root_ids)
    while queue:
        sid = queue.pop(0)
        span = by_id.get(sid)
        if not span:
            continue
        svc = span.get("service_name", "")
        if svc and svc not in seen:
            seen.add(svc)
            chain.append(svc)
        for cid in children.get(sid, []):
            queue.append(cid)

    return chain


def _find_root_cause_service(spans: list[dict]) -> str | None:
    """Find the deepest service with an error status in the span tree.

    'Deepest' means the span with the most ancestors in the tree that has
    status_code == 2. This is typically the originating cause of a failure.
    """
    by_id: dict[str, dict] = {}
    parent_map: dict[str, str] = {}

    for s in spans:
        sid = s.get("span_id") or s.get("id", "")
        by_id[sid] = s
        pid = s.get("parent_span_id")
        if pid:
            parent_map[sid] = pid

    def depth(sid: str) -> int:
        d = 0
        current = sid
        visited: set[str] = set()
        while current in parent_map and current not in visited:
            visited.add(current)
            current = parent_map[current]
            d += 1
        return d

    deepest_svc: str | None = None
    max_depth = -1

    for s in spans:
        if s.get("status_code") != 2:
            continue
        sid = s.get("span_id") or s.get("id", "")
        d = depth(sid)
        if d > max_depth:
            max_depth = d
            deepest_svc = s.get("service_name")

    return deepest_svc


@router.get("", response_model=TraceListResponse)
async def list_traces(
    service_name: str | None = Query(None),
    since: str | None = Query(None),
    limit: int = Query(50, ge=1, le=500),
):
    """List recent traces with optional filters.

    Returns call_chain (ordered service list) and root_cause_service for error
    traces. Computing these requires fetching individual trace spans, which we
    do in a bounded batch for the returned traces.
    """
    traces = await storage.list_traces(
        service_name=service_name, since=since, limit=limit,
    )

    # Enrich each trace summary with call_chain and root_cause_service
    enriched = []
    for trace in traces:
        trace_id = trace.get("trace_id", "")
        services_raw = trace.get("services", "")
        has_error = trace.get("has_error", 0)

        # Fetch spans for this trace to compute call chain
        spans = await storage.get_trace(trace_id)
        if spans:
            call_chain = _build_call_chain(spans)
            root_cause = _find_root_cause_service(spans) if has_error else None
        else:
            # Fallback: use the comma-separated services list
            if isinstance(services_raw, str):
                call_chain = [s.strip() for s in services_raw.split(",") if s.strip()]
            elif isinstance(services_raw, list):
                call_chain = services_raw
            else:
                call_chain = []
            root_cause = None

        enriched.append({
            **trace,
            "call_chain": call_chain,
            "root_cause_service": root_cause,
        })

    return {"data": enriched, "error": None}


@router.get("/slow", response_model=TraceListResponse)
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


@router.get("/errors", response_model=TraceListResponse)
async def list_error_traces(
    service_name: str | None = Query(None),
    limit: int = Query(20, ge=1, le=100),
):
    """List traces with error spans."""
    traces = await storage.get_error_traces(
        service_name=service_name, limit=limit,
    )
    return {"data": traces, "error": None}


@router.get("/{trace_id}/spans/{span_id}", response_model=SpanDetailResponse)
async def get_span_detail(trace_id: str, span_id: str):
    """Get full detail for a single span within a trace.

    Returns the span with computed self_time_ms, child_time_ms, and
    structured attributes, events, resource_attributes, and links.
    """
    spans = await storage.get_trace(trace_id)
    if not spans:
        return {"data": None, "error": "Trace not found"}

    target = None
    for s in spans:
        sid = s.get("span_id") or s.get("id", "")
        if sid == span_id:
            target = s
            break

    if not target:
        return {"data": None, "error": "Span not found"}

    # Compute self_time vs child_time
    total_ms = float(target.get("duration_ms", 0))
    child_time_ms = 0.0
    target_sid = target.get("span_id") or target.get("id", "")
    for s in spans:
        pid = s.get("parent_span_id")
        if pid == target_sid:
            child_time_ms += float(s.get("duration_ms", 0))
    self_time_ms = max(total_ms - child_time_ms, 0)

    # Extract structured data
    attributes = target.get("attributes", {}) or {}
    events = target.get("events", []) or []
    resource_attributes = target.get("resource_attributes", {}) or {}
    links = target.get("links", []) or []

    return {
        "data": {
            **target,
            "self_time_ms": round(self_time_ms, 3),
            "child_time_ms": round(child_time_ms, 3),
            "attributes": attributes,
            "events": events,
            "resource_attributes": resource_attributes,
            "links": links,
        },
        "error": None,
    }


@router.get("/{trace_id}", response_model=TraceDetailResponse)
async def get_trace(trace_id: str):
    """Get all spans for a trace (waterfall data)."""
    spans = await storage.get_trace(trace_id)
    if not spans:
        return {"data": None, "error": "Trace not found"}

    # Compute trace-level summary
    total_duration = max((s.get("duration_ms", 0) for s in spans), default=0)
    services = list({s["service_name"] for s in spans})
    has_errors = any(s.get("status_code") == 2 for s in spans)

    # Compute call chain and root cause
    call_chain = _build_call_chain(spans)
    root_cause_service = _find_root_cause_service(spans) if has_errors else None

    return {
        "data": {
            "trace_id": trace_id,
            "spans": spans,
            "summary": {
                "span_count": len(spans),
                "total_duration_ms": total_duration,
                "services": services,
                "has_errors": has_errors,
                "call_chain": call_chain,
                "root_cause_service": root_cause_service,
            },
        },
        "error": None,
    }
