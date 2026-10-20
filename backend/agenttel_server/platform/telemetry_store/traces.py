"""Trace summaries, shared by the stores that read raw spans."""

from __future__ import annotations

from collections.abc import Sequence

from agenttel_server.models.telemetry_store import SpanRecord, TraceSummary
from agenttel_server.platform.telemetry_store.series import to_utc


def summarize_trace(trace_id: str, spans: Sequence[SpanRecord]) -> TraceSummary:
    """One trace's summary from its spans; repeated span ids (retried batches) count once."""
    unique = {s.span_id: s for s in spans}.values()
    first = min(to_utc(s.start_time) for s in unique)
    last = max(to_utc(s.end_time) for s in unique)
    roots = [s for s in unique if not s.parent_span_id]
    root = min(roots or list(unique), key=lambda s: to_utc(s.start_time))
    return TraceSummary(
        trace_id=trace_id,
        start_time=first,
        end_time=last,
        duration_ms=(last - first).total_seconds() * 1000.0,
        span_count=len(unique),
        services=sorted({s.service_name for s in unique}),
        has_error=any(s.is_error for s in unique),
        root_service=root.service_name,
        root_operation=root.operation_name,
    )


def span_as_dict(span: SpanRecord) -> dict:
    """A span in the dict shape the trace API, agents and tools have always read."""
    return {
        "id": span.span_id,
        "span_id": span.span_id,
        "trace_id": span.trace_id,
        "parent_span_id": span.parent_span_id or None,
        "service_name": span.service_name,
        "operation_name": span.operation_name,
        "span_kind": span.span_kind,
        "status_code": span.status_code,
        "status_message": span.status_message,
        "is_error": span.is_error,
        "start_time": to_utc(span.start_time).isoformat(),
        "end_time": to_utc(span.end_time).isoformat(),
        "duration_ms": span.duration_ms,
        "attributes": span.attributes,
        "resource_attributes": span.resource_attributes,
        "events": span.events,
    }
