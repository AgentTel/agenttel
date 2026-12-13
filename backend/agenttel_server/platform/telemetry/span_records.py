"""Ingest rules for spans, as pure functions: what the receiver stores.

    flat span dict (OTLP after flattening, /api/ingest/spans, the demo seed)
      │ time ........ end → start + duration → recorded_at → now
      │               more than 5 min in the future → now; older than raw retention → rejected
      │ is_error .... span_is_error() (OTel rules)
      │ weight ...... tracestate ot=th:T → 2^56 / (2^56 − T); else SampleRate; else 1,
      │               finite and at most MAX_SAMPLE_WEIGHT
      │ kind ........ OTel name (SERVER, CLIENT, ...) from a number, SPAN_KIND_* or any case; UNSPECIFIED when absent
      │ operation ... SERVER span named with a raw path + http.route → "METHOD route"
      │ names ....... service and operation names cut to 256 characters (capped_name), counted as truncated
      │ attributes .. agenttel.* resource keys apply to the span unless it sets its own;
      │               registry types for known keys; ≤ 128 per span; values over 4 KB cut
      │ events ...... ≤ 128 per span
      ▼
    SpanRecord

No I/O here: ingestion.py does the writes. The per-service operation cap
needs what discovery already knows, so it's a separate step
(``apply_operation_cap``).
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Iterable, Mapping, MutableMapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from ulid import ULID

from agenttel_server.models.attribute_registry import ATTRIBUTE_TYPES
from agenttel_server.models.service import MAX_NAME_CHARS, capped_name
from agenttel_server.models.telemetry_store import SpanRecord, kept_from
from agenttel_server.platform.telemetry.errors import otel_status_code, span_is_error

MAX_ATTRIBUTES = 128
MAX_EVENTS = 128
MAX_VALUE_CHARS = 4096
TRUNCATED_MARKER = "…[truncated]"
FUTURE_TOLERANCE = timedelta(minutes=5)
OTHER_OPERATION = "__other__"
MAX_SAMPLE_WEIGHT = 1_000_000.0  # one span standing for a million: far past any real sampler

_THRESHOLD_SPACE = 2**56
_TH_FIELD = re.compile(r"(?:^|;)th:([0-9a-f]{1,14})(?:;|$)")
# A path segment that is an id: a run of digits, a UUID, or a long hex string.
_RAW_PATH_SEGMENT = re.compile(
    r"/(\d+|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|[0-9a-fA-F]{16,})(?=/|$|\?)",
)
_HTTP_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "TRACE", "CONNECT"}
_SPAN_KINDS = {0: "UNSPECIFIED", 1: "INTERNAL", 2: "SERVER", 3: "CLIENT", 4: "PRODUCER", 5: "CONSUMER"}


@dataclass
class BuildResult:
    """What one request's spans became."""

    records: list[SpanRecord] = field(default_factory=list)
    rejected: int = 0  # older than the raw retention: reported as OTLP partial success
    truncated: int = 0  # names, attributes or events dropped or cut
    invalid_weights: int = 0  # a sampling threshold or SampleRate we couldn't use


def _parse_time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _duration_ms(span: Mapping[str, Any]) -> float | None:
    """The span's own duration when it's a finite, non-negative number; else None."""
    try:
        value = float(span.get("duration_ms"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) and value >= 0 else None


def span_times(span: Mapping[str, Any], now: datetime) -> tuple[datetime, datetime]:
    """(start, end) for a span; end is the SLI time, clamped when it's in the future."""
    duration = timedelta(milliseconds=_duration_ms(span) or 0.0)
    start = _parse_time(span.get("start_time"))
    end = _parse_time(span.get("end_time"))
    if end is None and start is not None:
        end = start + duration
    if end is None:
        end = _parse_time(span.get("recorded_at")) or now
    if end > now + FUTURE_TOLERANCE:  # a client clock running ahead
        end = now
    if start is None or start > end:
        start = end - duration
    return start, end


def sample_weight(span: Mapping[str, Any]) -> tuple[float, bool]:
    """(adjusted count, whether the sampling data was usable). Unsampled spans weigh 1."""
    trace_state = str(span.get("trace_state") or "")
    for member in trace_state.split(","):
        key, _, value = member.strip().partition("=")
        if key != "ot":
            continue
        match = _TH_FIELD.search(value)
        if match is None:
            continue
        # At most 14 hex digits, so the threshold is below 2^56 and the weight finite,
        # but it can reach 2^56: capped like SampleRate.
        threshold = int(match.group(1).ljust(14, "0"), 16)
        return _capped(_THRESHOLD_SPACE / (_THRESHOLD_SPACE - threshold))
    attributes = span.get("attributes")
    if isinstance(attributes, Mapping) and "SampleRate" in attributes:
        try:
            rate = float(attributes["SampleRate"])
        except (TypeError, ValueError):
            return 1.0, False
        if not math.isfinite(rate) or rate < 1:
            return 1.0, False
        return _capped(rate)
    return 1.0, True


def _capped(weight: float) -> tuple[float, bool]:
    """A weight above MAX_SAMPLE_WEIGHT counts as MAX_SAMPLE_WEIGHT and as unusable data:
    one span standing for 2^56 requests (or infinity) would make totals, and every
    budget computed from them, meaningless or NaN."""
    if weight > MAX_SAMPLE_WEIGHT:
        return MAX_SAMPLE_WEIGHT, False
    return weight, True


def span_kind(value: Any) -> str:
    """The OTel span kind name (SERVER, CLIENT, ...); UNSPECIFIED when the span doesn't say.

    Senders spell it 2, "2", "SPAN_KIND_SERVER" or "server"; discovery and the
    SLO agent compare names, so every store gets the same one.
    """
    if isinstance(value, str):
        value = value.strip()
        if value.isdigit():
            value = int(value)
    if isinstance(value, int) and not isinstance(value, bool):
        return _SPAN_KINDS.get(value, "UNSPECIFIED")
    name = str(value or "").upper().removeprefix("SPAN_KIND_")
    return name if name in _SPAN_KINDS.values() else "UNSPECIFIED"


def operation_name(span: Mapping[str, Any]) -> str:
    """The span's operation: a SERVER span named with a raw path gets its route instead."""
    name = str(span.get("operation_name") or "")
    attributes = span.get("attributes")
    if (
        span_kind(span.get("span_kind")) != "SERVER"
        or not isinstance(attributes, Mapping)
        or not attributes.get("http.route")
        or not _RAW_PATH_SEGMENT.search(name)
    ):
        return name
    method = attributes.get("http.request.method") or attributes.get("http.method")
    first = name.split(" ", 1)[0].upper()
    if not method and first in _HTTP_METHODS:
        method = first
    route = str(attributes["http.route"])
    return f"{str(method).upper()} {route}" if method else route


def _typed(key: str, value: Any) -> Any:
    """``value`` as its registry type when the key is known and the value converts."""
    kind = ATTRIBUTE_TYPES.get(key)
    if kind is None or value is None:
        return value
    try:
        if kind == "boolean":
            if isinstance(value, bool):
                return value
            if isinstance(value, str) and value.lower() in ("true", "false"):
                return value.lower() == "true"
            if isinstance(value, (int, float)) and value in (0, 1):
                return bool(value)
            return value
        if isinstance(value, (bool, list, dict)):
            return value
        if kind == "int":
            number = float(value)
            return int(number) if number.is_integer() else number
        if kind == "double":
            return float(value)
        if kind == "string":
            return value if isinstance(value, str) else str(value)
    except (TypeError, ValueError):
        return value
    return value


def _finite(value: Any) -> Any:
    """``value`` with NaN and infinite numbers inside lists and maps as text, as at the top level."""
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, list):
        return [_finite(v) for v in value]
    if isinstance(value, dict):
        return {k: _finite(v) for k, v in value.items()}
    return value


def _cut(value: Any) -> tuple[Any, bool]:
    if isinstance(value, (list, dict)):
        text = json.dumps(value, default=str)
        if len(text) <= MAX_VALUE_CHARS:
            return value, False
        value = text
    if isinstance(value, str) and len(value) > MAX_VALUE_CHARS:
        return value[: MAX_VALUE_CHARS - len(TRUNCATED_MARKER)] + TRUNCATED_MARKER, True
    return value, False


def typed_attributes(attributes: Mapping[str, Any]) -> tuple[dict[str, Any], int]:
    """Attributes with registry types, at most MAX_ATTRIBUTES, long values cut; and how many were cut or dropped."""
    result: dict[str, Any] = {}
    truncated = 0
    for key, value in attributes.items():
        if len(result) >= MAX_ATTRIBUTES:
            truncated += 1
            continue
        if value is None:
            continue
        typed = _typed(key, value)
        if isinstance(typed, float) and not math.isfinite(typed):
            # NaN and infinity aren't JSON: kept as text, they never break a trace read.
            typed = value if isinstance(value, str) else str(value)
        value, was_cut = _cut(_finite(typed))
        truncated += was_cut
        result[key] = value
    return result, truncated


def _agenttel_resource(resource: Any) -> dict[str, Any]:
    """The resource's agenttel.* attributes. The SDKs put topology (tier, team, domain,
    dependencies) on the resource, and discovery and the derive pass read span
    attributes, so without this an SDK service was always tier "standard" with no
    dependencies."""
    if not isinstance(resource, Mapping):
        return {}
    return {str(k): v for k, v in resource.items() if str(k).startswith("agenttel.")}


def build_span_records(
    spans: Iterable[Mapping[str, Any]], *, now: datetime, raw_retention_days: int,
) -> BuildResult:
    """Apply every rule to a request's flat spans. Spans without a service or name are skipped."""
    result = BuildResult()
    oldest = kept_from(raw_retention_days, now)  # None: kept forever
    for span in spans:
        service = str(span.get("service_name") or "")
        if not service or not span.get("operation_name"):
            continue
        start, end = span_times(span, now)
        if oldest is not None and end < oldest:
            result.rejected += 1
            continue
        raw_attributes = span.get("attributes")
        resource = span.get("resource_attributes")
        attributes, truncated = typed_attributes({
            **_agenttel_resource(resource),
            **(raw_attributes if isinstance(raw_attributes, Mapping) else {}),
        })
        events = [_finite(e) for e in (span.get("events") or [])]
        if len(events) > MAX_EVENTS:
            truncated += len(events) - MAX_EVENTS
            events = events[:MAX_EVENTS]
        weight, weight_ok = sample_weight(span)
        result.invalid_weights += not weight_ok
        operation = operation_name(span)
        # A cut name is counted with the cut attributes: two names that share their first 256 characters are one.
        truncated += (len(service) > MAX_NAME_CHARS) + (len(operation) > MAX_NAME_CHARS)
        result.truncated += truncated
        span_id = str(span.get("span_id") or ULID())
        result.records.append(SpanRecord(
            trace_id=str(span.get("trace_id") or span_id),
            span_id=span_id,
            parent_span_id=str(span.get("parent_span_id") or ""),
            service_name=capped_name(service),
            operation_name=capped_name(operation),
            span_kind=span_kind(span.get("span_kind")),
            start_time=start,
            end_time=end,
            # NaN, infinite or negative durations would break every store's latency histogram.
            duration_ms=_duration_ms(span) or (end - start).total_seconds() * 1000.0,
            status_code=otel_status_code(span.get("status_code")),
            status_message=str(span.get("status_message") or ""),
            is_error=span_is_error(span),
            sample_weight=weight,
            attributes=attributes,
            resource_attributes=(
                {str(k): str(v) for k, v in resource.items()} if isinstance(resource, Mapping) else {}
            ),
            events=events,
        ))
    return result


def apply_operation_cap(
    records: Sequence[SpanRecord], known: MutableMapping[str, set[str]], cap: int,
) -> int:
    """Rename operations past a service's cap to ``__other__``; returns how many spans were renamed.

    ``known`` is what discovery has seen per service (updated here as new
    operations fit under the cap). Approximate across ingest processes,
    which is enough for a guard.
    """
    renamed = 0
    for record in records:
        operations = known.setdefault(record.service_name, set())
        if record.operation_name in operations:
            continue
        if len(operations) < cap:
            operations.add(record.operation_name)
            continue
        record.operation_name = OTHER_OPERATION
        renamed += 1
    return renamed


def dedup_token(tenant_id: str, records: Sequence[SpanRecord]) -> str:
    """The same for a batch resent as is, whatever the order of its spans."""
    digest = hashlib.sha256(tenant_id.encode())
    for span_id in sorted(r.span_id for r in records):
        digest.update(b"\0" + span_id.encode())
    return digest.hexdigest()
