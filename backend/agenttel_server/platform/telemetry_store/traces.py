"""What a trace's raw spans make: the summary the stores give, the span dict the trace API, agents
and tools read, each span's self and child time, and its status code in a count."""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any, Literal, NamedTuple

from agenttel_server.models.telemetry_store import (
    SpanCount,
    SpanGroup,
    SpanGroupBy,
    SpanRecord,
    TraceSummary,
)
from agenttel_server.platform.telemetry_store.attributes import read_back
from agenttel_server.platform.telemetry_store.series import to_utc

# A span's status code, as every store reads it: ClickHouse from its http_status and grpc_status columns
# (migration 0005), Postgres in SQL, memory here. The first of its keys holding a whole number in range,
# as a number or as text written as one ("503", "503.0"): a bool, any other text or a fraction there is no
# code, and the next key is read.
HTTP_STATUS_KEYS = ("http.response.status_code", "http.status_code")
GRPC_STATUS_KEYS = ("rpc.grpc.status_code",)
HTTP_STATUS_CODES = (1, 65535)
GRPC_STATUS_CODES = (0, 32767)  # 0 is OK, a status like any other
STATUS_TEXT = r"[0-9]+(\.0+)?"  # ASCII digits, whole: no sign, exponent or space
_STATUS_TEXT = re.compile(STATUS_TEXT)
Scheme = Literal["http", "grpc"]
_SCHEME_ORDER = {"http": 0, "grpc": 1, None: 2}


class SelfAndChild(NamedTuple):
    """A span's duration split in two, in ms: the two add up to its ``duration_ms``."""

    self_ms: float
    child_ms: float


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


def self_and_child_times(spans: Sequence[SpanRecord]) -> dict[str, SelfAndChild]:
    """Each span's self and child time, by span id.

    Child time is how long the span had a direct child running: the union of its children's
    [start, end], each clipped to the span's own, so children running side by side count once,
    a child running past its parent counts only inside it, and clock skew can't make it negative.
    It's at most ``duration_ms`` (which ingest can take apart from the two times), and self time
    is the rest, so the two add up to ``duration_ms``. A grandchild counts for its own parent only.

    Jaeger's self time (jaeger-ui ``utils/compute-span-self-time.ts``) and Datadog's active span,
    one with "no direct child span at that time interval" (datadog-agent 7.20
    ``pkg/trace/stats/sublayers.go``), are the same measure.
    """
    children: dict[str, dict[str, SpanRecord]] = {}
    for span in spans:
        if span.parent_span_id and span.parent_span_id != span.span_id:
            # Keyed by id, so a copy of a child from a retried batch counts once.
            children.setdefault(span.parent_span_id, {})[span.span_id] = span
    times: dict[str, SelfAndChild] = {}
    for span in spans:
        lo, hi = to_utc(span.start_time), to_utc(span.end_time)
        clipped = sorted(
            (max(to_utc(c.start_time), lo), min(to_utc(c.end_time), hi))
            for c in children.get(span.span_id, {}).values()
        )
        busy = timedelta(0)
        run: tuple[datetime, datetime] | None = None  # the children's current stretch without a gap
        for start, end in clipped:
            if end <= start:  # no length, or wholly outside the span
                continue
            if run is not None and start <= run[1]:
                run = (run[0], max(run[1], end))
                continue
            if run is not None:
                busy += run[1] - run[0]
            run = (start, end)
        if run is not None:
            busy += run[1] - run[0]
        child = max(0.0, min(busy / timedelta(milliseconds=1), span.duration_ms))
        times[span.span_id] = SelfAndChild(span.duration_ms - child, child)
    return times


def _code(attributes: Mapping[str, Any], keys: Sequence[str], codes: tuple[int, int]) -> int | None:
    for key in keys:
        value = read_back(attributes.get(key))  # as every store keeps it: bytes as text, an array as JSON
        if value is None or isinstance(value, bool) or (isinstance(value, str) and not _STATUS_TEXT.fullmatch(value)):
            continue
        number = float(value)
        if math.isfinite(number) and number.is_integer() and codes[0] <= number <= codes[1]:
            return int(number)
    return None


def status_codes(attributes: Mapping[str, Any]) -> tuple[int | None, int | None]:
    """A span's HTTP and gRPC status codes, each None where it has none."""
    return _code(attributes, HTTP_STATUS_KEYS, HTTP_STATUS_CODES), _code(attributes, GRPC_STATUS_KEYS, GRPC_STATUS_CODES)


def status_of(http: int | None, grpc: int | None) -> tuple[Scheme | None, int | None]:
    """The status a span with these codes is counted under: its gRPC code when it has one, since gRPC
    answers HTTP 200 whatever the call did, else its HTTP code, else none (None, None)."""
    if grpc is not None:
        return "grpc", grpc
    if http is not None:
        return "http", http
    return None, None


def status_key(attributes: Mapping[str, Any]) -> tuple[Scheme | None, int | None]:
    """The status a span is counted under, from its attributes."""
    return status_of(*status_codes(attributes))


def span_count(
    rows: Iterable[tuple[int | None, int | None, int, float, float]], *, cap: int, by: SpanGroupBy | None,
) -> SpanCount:
    """``count_spans``' answer from a store's (HTTP code, gRPC code, spans, weight, heaviest) rows, a code
    None where there's none: with ``by=STATUS`` a group per status (``status_of``), heaviest first, and the
    count is their sums."""
    groups: dict[tuple[Scheme | None, int | None], tuple[int, float]] = {}
    heaviest = 0.0
    for http, grpc, spans, weight, top in rows:
        if not spans:
            continue
        status = status_of(http, grpc)
        counted, weighed = groups.get(status, (0, 0.0))
        groups[status] = (counted + int(spans), weighed + float(weight))
        heaviest = max(heaviest, float(top))
    ordered = sorted(
        groups.items(), key=lambda item: (-item[1][1], _SCHEME_ORDER[item[0][0]], item[0][1] or 0),
    )
    spans = sum(counted for _, (counted, _) in ordered)
    return SpanCount(
        spans=spans,
        weight=math.fsum(weighed for _, (_, weighed) in ordered),
        heaviest=heaviest,
        capped=spans >= cap,
        groups=[
            SpanGroup(scheme=scheme, code=code, spans=counted, weight=weighed)
            for (scheme, code), (counted, weighed) in ordered
        ] if by == SpanGroupBy.STATUS else None,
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
