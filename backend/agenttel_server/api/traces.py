"""Traces API endpoints for APM span data."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Literal, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Query

from agenttel_server.api.response_models import (
    SpanDetailResponse,
    TraceDetailResponse,
    TraceListResponse,
)
from agenttel_server.api.time_range import optional_range
from agenttel_server.models.telemetry_store import SpanOrder, SpanQuery, TraceQuery, TraceSummary
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.telemetry_store import telemetry_store
from agenttel_server.platform.telemetry_store.base import MAX_LOOKUP_RANGE, MAX_TRACES
from agenttel_server.platform.telemetry_store.traces import self_and_child_times, span_as_dict
from agenttel_server.platform.time_range import TimeRange

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/traces", tags=["traces"])

# Raw spans are kept RETENTION_RAW_DAYS (30 by default), so a trace an old incident or proposal links to
# may be gone.
TRACE_NOT_FOUND = "Trace not found or expired"
# Without a start, lists look back this far, widening until they have enough traces.
RECENT_LOOKBACKS = (timedelta(hours=1), timedelta(days=1), timedelta(days=7))
TRACE_FETCH_CONCURRENCY = 8

Query_ = TypeVar("Query_", TraceQuery, SpanQuery)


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


async def _trace_detail_spans(trace_id: str) -> list[dict]:
    """A trace's spans, each with its ``self_time_ms`` and ``child_time_ms`` (see ``self_and_child_times``)."""
    spans = await telemetry_store.get_trace(get_tenant_id(), trace_id)
    times = self_and_child_times(spans)
    # To the nanosecond, the grain of the duration_ms ingest takes from OTLP, so the two
    # still add up to it (rounded to the microsecond, a 12.345678 ms span's two missed it
    # by 0.0003 ms). Self time is rounded from its own figure, not taken off a rounded
    # child time, so it's never below 0.
    return [
        {
            **span_as_dict(s),
            "self_time_ms": round(times[s.span_id].self_ms, 6),
            "child_time_ms": round(times[s.span_id].child_ms, 6),
        }
        for s in spans
    ]


async def _spans_of(traces: list[TraceSummary]) -> list[list[dict]]:
    """Each trace's spans, fetched a few at a time instead of one after another."""
    gate = asyncio.Semaphore(TRACE_FETCH_CONCURRENCY)

    async def one(trace_id: str) -> list[dict]:
        async with gate:
            return await _trace_spans(trace_id)

    return list(await asyncio.gather(*(one(t.trace_id) for t in traces)))


async def _recent(find: Callable[[str, Query_], Awaitable[list]], query: Query_) -> list:
    """What ``find`` answers for ``query``; without a start, from the last hour, day or week.

    The store looks at the last hour by default, which would leave the service page's
    list empty after an hour without traffic. Widening only when too few came back
    keeps a busy install's query to the last hour.
    """
    if query.start is not None:
        return await find(get_tenant_id(), query)
    end = datetime.now(timezone.utc)
    found: list = []
    for lookback in RECENT_LOOKBACKS:
        found = await find(get_tenant_id(), query.model_copy(update={"start": end - lookback, "end": end}))
        if len(found) >= query.limit:
            break
    return found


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
    """The range asked for, if the store can look it up: at most 7 days at a time."""
    if time_range is not None and time_range.end - time_range.start > MAX_LOOKUP_RANGE:
        raise HTTPException(status_code=422, detail="Traces can be listed over at most 7 days.")
    return time_range


async def _span_key(
    service_name: str | None = Query(None),
    operation: str | None = Query(None, min_length=1, description="One operation of service_name"),
    entry: Literal["served"] | None = Query(
        None, description="served: only the requests the service served (its entry spans), as an SLO counts them",
    ),
) -> dict:
    """Whose spans a span list holds: a service's, one of its operations', and with ``entry=served`` only
    what a served key's SLI counts (``SpanQuery.entry_only``). Open in Traces sends an SLO's, as the
    drill's ``traces_link`` names them, so the list holds the spans its bars count."""
    if operation is not None and not service_name:
        raise HTTPException(status_code=422, detail="give operation with its service_name")
    return {"service_name": service_name, "operation_name": operation, "entry_only": entry == "served"}


async def _spans(query: SpanQuery, time_range: TimeRange | None) -> list[dict]:
    if time_range is not None:
        query = query.model_copy(update={"start": time_range.start, "end": time_range.end})
    return [span_as_dict(s) for s in await _recent(telemetry_store.find_spans, query)]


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
    the newest (see ``_recent``).

    Returns call_chain (ordered service list) and root_cause_service for error
    traces, computed from each returned trace's spans. At most 100 traces per
    call (the telemetry store's limit), whatever ``limit`` asks for.
    """
    if since is not None and time_range is not None:
        raise HTTPException(status_code=422, detail="give either since or from and to, not both")
    traces = await _recent(telemetry_store.find_traces, TraceQuery(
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
    min_duration_ms: float = Query(1000.0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    key: dict = Depends(_span_key),
    time_range: TimeRange | None = Depends(_lookup_range),
):
    """Spans at or over the duration threshold, slowest first: of ``service_name``, of one of its
    ``operation``s, and with ``entry=served`` only the requests it served.

    Over ``from`` and ``to`` when given, otherwise the recent ones (see ``_recent``). Open in Traces
    sends a latency SLO's own threshold, as its user set it, so this lists from there: it can also hold the
    few spans just over it that the SLO's bars, counting above the top of that histogram bucket, count as
    under. A service chart's link sends the top of its p99's bucket at full precision, so there this ``>=``
    differs from its list's ``>`` only on a span of exactly that duration.
    """
    query = SpanQuery(**key, min_duration_ms=min_duration_ms, order=SpanOrder.SLOWEST, limit=limit)
    return {"data": await _spans(query, time_range), "error": None}


@router.get("/errors", response_model=TraceListResponse)
async def list_error_traces(
    limit: int = Query(20, ge=1, le=100),
    key: dict = Depends(_span_key),
    time_range: TimeRange | None = Depends(_lookup_range),
):
    """Error spans, newest first: of ``service_name``, of one of its ``operation``s, and with
    ``entry=served`` only the requests it served.

    Over ``from`` and ``to`` when given, otherwise the newest (see ``_recent``).
    """
    query = SpanQuery(**key, errors_only=True, order=SpanOrder.NEWEST, limit=limit)
    return {"data": await _spans(query, time_range), "error": None}


@router.get("/{trace_id}/spans/{span_id}", response_model=SpanDetailResponse)
async def get_span_detail(trace_id: str, span_id: str):
    """Get full detail for a single span within a trace.

    Returns the span with its self_time_ms and child_time_ms, the same figures
    ``GET /api/traces/{trace_id}`` gives it, and its attributes, events,
    resource_attributes and links.
    """
    spans = await _trace_detail_spans(trace_id)
    if not spans:
        return {"data": None, "error": TRACE_NOT_FOUND}

    target = next((s for s in spans if s["span_id"] == span_id), None)
    if not target:
        return {"data": None, "error": "Span not found"}

    return {"data": {**target, "links": target.get("links", []) or []}, "error": None}


@router.get("/{trace_id}", response_model=TraceDetailResponse)
async def get_trace(trace_id: str):
    """Get all spans for a trace (waterfall data), each with its self and child time."""
    spans = await _trace_detail_spans(trace_id)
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
