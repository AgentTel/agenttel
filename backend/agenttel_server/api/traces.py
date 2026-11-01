"""Traces API endpoints for APM span data."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query

from agenttel_server.api.response_models import (
    SpanDetailResponse,
    TraceDetailResponse,
    TraceListResponse,
)
from agenttel_server.api.time_range import optional_range
from agenttel_server.models.telemetry_store import TraceQuery, TraceSummary
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.telemetry_store import telemetry_store
from agenttel_server.platform.telemetry_store.base import MAX_LOOKUP_RANGE, MAX_TRACES
from agenttel_server.platform.telemetry_store.traces import span_as_dict
from agenttel_server.platform.time_range import TimeRange

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/traces", tags=["traces"])

# Raw spans are kept 7 days, so a trace an old incident or proposal links to may be gone.
TRACE_NOT_FOUND = "Trace not found or expired"
# Without a start, lists look back this far, widening until they have enough traces.
RECENT_LOOKBACKS = (timedelta(hours=1), timedelta(days=1), timedelta(days=7))
TRACE_FETCH_CONCURRENCY = 8


def _build_call_chain(spans: list[dict]) -> list[str]:
    """Build an ordered service call chain from span parent relationships.

    Walks the span tree from root(s) downward, producing a list of distinct
    services in the order they are first encountered (breadth-first).
    """
    by_id: dict[str, dict] = {s.get("span_id") or s.get("id", ""): s for s in spans}
    children: dict[str, list[str]] = {}
    root_ids: list[str] = []

    for s in spans:
        sid = s.get("span_id") or s.get("id", "")
        pid = s.get("parent_span_id")
        if pid and pid in by_id:
            children.setdefault(pid, []).append(sid)
        else:
            root_ids.append(sid)

    # Sort children by start_time so the chain reflects temporal order
    for pid in children:
        children[pid].sort(
            key=lambda cid: by_id[cid].get("start_time", ""),
        )

    # BFS to get service order. A span id sent twice can make a loop, so each is walked once.
    seen: set[str] = set()
    walked: set[str] = set()
    chain: list[str] = []
    queue = deque(root_ids)
    while queue:
        sid = queue.popleft()
        span = by_id.get(sid)
        if not span or sid in walked:
            continue
        walked.add(sid)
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
    parent_map: dict[str, str] = {}

    for s in spans:
        sid = s.get("span_id") or s.get("id", "")
        pid = s.get("parent_span_id")
        if pid:
            parent_map[sid] = pid

    depths: dict[str, int] = {}

    def depth(sid: str) -> int:
        # Walk up to a span already known, then fill in the way back: a deep chain costs once.
        path: list[str] = []
        on_path: set[str] = set()
        current = sid
        while current in parent_map and current not in depths and current not in on_path:
            path.append(current)
            on_path.add(current)
            current = parent_map[current]
        if current in on_path:  # a loop: each span in it is as deep as the loop is long
            loop = path[path.index(current):]
            del path[-len(loop):]
            depths.update(dict.fromkeys(loop, len(loop)))
        d = depths.get(current, 0)
        for span_id in reversed(path):
            d += 1
            depths[span_id] = d
        return depths.get(sid, 0)

    deepest_svc: str | None = None
    max_depth = -1

    for s in spans:
        if not (s.get("is_error") or s.get("status_code") == 2):
            continue
        sid = s.get("span_id") or s.get("id", "")
        d = depth(sid)
        if d > max_depth:
            max_depth = d
            deepest_svc = s.get("service_name")

    return deepest_svc


async def _trace_spans(trace_id: str) -> list[dict]:
    spans = await telemetry_store.get_trace(get_tenant_id(), trace_id)
    return [span_as_dict(s) for s in spans]


async def _spans_of(traces: list[TraceSummary]) -> list[list[dict]]:
    """Each trace's spans, fetched a few at a time instead of one after another."""
    gate = asyncio.Semaphore(TRACE_FETCH_CONCURRENCY)

    async def one(trace_id: str) -> list[dict]:
        async with gate:
            return await _trace_spans(trace_id)

    return list(await asyncio.gather(*(one(t.trace_id) for t in traces)))


async def _recent_traces(query: TraceQuery) -> list[TraceSummary]:
    """``query``'s traces; without a start, the newest ones from the last hour, day or week.

    The store looks at the last hour by default, which left the Traces page
    empty after an hour without traffic. Widening only when too few came
    back keeps a busy install's query to the last hour.
    """
    if query.start is not None:
        return await telemetry_store.find_traces(get_tenant_id(), query)
    end = datetime.now(timezone.utc)
    traces: list[TraceSummary] = []
    for lookback in RECENT_LOOKBACKS:
        traces = await telemetry_store.find_traces(
            get_tenant_id(), query.model_copy(update={"start": end - lookback, "end": end}),
        )
        if len(traces) >= query.limit:
            break
    return traces


def _since(since: str | None) -> datetime | None:
    if not since:
        return None
    try:
        parsed = datetime.fromisoformat(since.replace("Z", "+00:00"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid since timestamp: {exc}") from exc
    if parsed.tzinfo is None:
        return parsed
    try:
        return parsed.astimezone(timezone.utc)
    except OverflowError:  # a time at the end of the calendar, with an offset that takes it past
        raise HTTPException(status_code=422, detail="since is out of range") from None


async def _lookup_range(time_range: TimeRange | None = Depends(optional_range)) -> TimeRange | None:
    """The range asked for, if the store can look it up: raw spans are kept 7 days."""
    if time_range is not None and time_range.end - time_range.start > MAX_LOOKUP_RANGE:
        raise HTTPException(status_code=422, detail="Traces can be listed over at most 7 days.")
    return time_range


def _span_query(
    service_name: str | None, time_range: TimeRange | None, limit: int, **filters: bool | float,
) -> TraceQuery:
    """The traces to read for ``limit`` spans of a service or of everything.

    A trace with the service in it can have failed or been slow somewhere else, so
    the newest ``limit`` of them may hold none of the spans asked for while older
    ones in the range do. A service over a range reads as many traces as the store
    allows.
    """
    return TraceQuery(
        service_name=service_name,
        start=time_range.start if time_range else None,
        end=time_range.end if time_range else None,
        limit=MAX_TRACES if service_name and time_range else limit,
        **filters,
    )


def _span_fits(span: dict, service_name: str | None, time_range: TimeRange | None) -> bool:
    """A trace comes back whole, so a span of it can be another service's or past the range."""
    if service_name is not None and span["service_name"] != service_name:
        return False
    # By when it ended, as the store picks traces
    return time_range is None or time_range.start <= datetime.fromisoformat(span["end_time"]) < time_range.end


@router.get("", response_model=TraceListResponse)
async def list_traces(
    service_name: str | None = Query(None),
    since: str | None = Query(None),
    min_duration_ms: float | None = Query(None, ge=0),
    limit: int = Query(50, ge=1, le=500),
    time_range: TimeRange | None = Depends(_lookup_range),
):
    """List traces, newest first, with optional filters.

    Over ``from`` and ``to`` when given, exactly that range, at most 7 days; otherwise
    the newest (see ``_recent_traces``).

    Returns call_chain (ordered service list) and root_cause_service for error
    traces, computed from each returned trace's spans. At most 100 traces per
    call (the telemetry store's limit), whatever ``limit`` asks for.
    """
    if since is not None and time_range is not None:
        raise HTTPException(status_code=422, detail="give either since or from and to, not both")
    traces = await _recent_traces(TraceQuery(
        service_name=service_name,
        start=time_range.start if time_range else _since(since),
        end=time_range.end if time_range else None,
        min_duration_ms=min_duration_ms, limit=min(limit, MAX_TRACES),
    ))
    enriched = []
    for trace, spans in zip(traces, await _spans_of(traces)):
        enriched.append({
            "trace_id": trace.trace_id,
            "start_time": trace.start_time.isoformat(),
            "end_time": trace.end_time.isoformat(),
            "span_count": trace.span_count,
            "root_duration_ms": trace.duration_ms,
            "services": ",".join(trace.services),
            "has_error": int(trace.has_error),
            "root_service": trace.root_service,
            "root_operation": trace.root_operation,
            "call_chain": _build_call_chain(spans) if spans else list(trace.services),
            "root_cause_service": _find_root_cause_service(spans) if trace.has_error else None,
        })
    return {"data": enriched, "error": None}


@router.get("/slow", response_model=TraceListResponse)
async def list_slow_traces(
    service_name: str | None = Query(None),
    min_duration_ms: float = Query(1000.0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    time_range: TimeRange | None = Depends(_lookup_range),
):
    """Spans at or over the duration threshold, slowest first, from the newest slow traces.

    Over ``from`` and ``to`` when given, otherwise the newest (see ``_recent_traces``).
    """
    traces = await _recent_traces(_span_query(service_name, time_range, limit, min_duration_ms=min_duration_ms))
    spans = [
        span for trace_spans in await _spans_of(traces) for span in trace_spans
        if span["duration_ms"] >= min_duration_ms and _span_fits(span, service_name, time_range)
    ]
    spans.sort(key=lambda s: s["duration_ms"], reverse=True)
    return {"data": spans[:limit], "error": None}


@router.get("/errors", response_model=TraceListResponse)
async def list_error_traces(
    service_name: str | None = Query(None),
    limit: int = Query(20, ge=1, le=100),
    time_range: TimeRange | None = Depends(_lookup_range),
):
    """Error spans from failed traces, newest first.

    Over ``from`` and ``to`` when given, otherwise the newest (see ``_recent_traces``).
    """
    traces = await _recent_traces(_span_query(service_name, time_range, limit, errors_only=True))
    spans = [
        span for trace_spans in await _spans_of(traces) for span in trace_spans
        if span["is_error"] and _span_fits(span, service_name, time_range)
    ]
    spans.sort(key=lambda s: s["end_time"], reverse=True)
    return {"data": spans[:limit], "error": None}


@router.get("/{trace_id}/spans/{span_id}", response_model=SpanDetailResponse)
async def get_span_detail(trace_id: str, span_id: str):
    """Get full detail for a single span within a trace.

    Returns the span with computed self_time_ms, child_time_ms, and
    structured attributes, events, resource_attributes, and links.
    """
    spans = await _trace_spans(trace_id)
    if not spans:
        return {"data": None, "error": TRACE_NOT_FOUND}

    target = next((s for s in spans if s["span_id"] == span_id), None)
    if not target:
        return {"data": None, "error": "Span not found"}

    total_ms = float(target.get("duration_ms", 0))
    child_time_ms = sum(float(s.get("duration_ms", 0)) for s in spans if s.get("parent_span_id") == span_id)
    self_time_ms = max(total_ms - child_time_ms, 0)

    return {
        "data": {
            **target,
            "self_time_ms": round(self_time_ms, 3),
            "child_time_ms": round(child_time_ms, 3),
            "links": target.get("links", []) or [],
        },
        "error": None,
    }


@router.get("/{trace_id}", response_model=TraceDetailResponse)
async def get_trace(trace_id: str):
    """Get all spans for a trace (waterfall data)."""
    spans = await _trace_spans(trace_id)
    if not spans:
        return {"data": None, "error": TRACE_NOT_FOUND}

    total_duration = max((s.get("duration_ms", 0) for s in spans), default=0)
    services = list({s["service_name"] for s in spans})
    has_errors = any(s["is_error"] for s in spans)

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
