"""Telemetry ingestion endpoints.

Two trace endpoints:
  POST /v1/traces            — Typed OTLP HTTP receiver (full Pydantic models)
  POST /api/ingest/spans     — Convenience endpoint for easy testing (flat spans)

Both require an ``X-AgentTel-API-Key`` ingest key, checked before the body is read
(api/otlp_codec.OtlpRoute). Only with ``AUTH_ENABLED=false``, which is never the
default, are requests accepted without a key, scoped to the ``"default"`` tenant.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from agenttel_server.api.otlp_codec import PROTOBUF_BODY_DOC, OtlpRoute
from agenttel_server.api.otlp_values import flat_attributes, resource_as_text
from agenttel_server.data.ingestion import telemetry_ingestion
from agenttel_server.middleware.ingest_auth import IngestionContext, verify_ingest_api_key
from agenttel_server.models.otlp import ExportTraceServiceRequest, OtlpKeyValue
from agenttel_server.platform.ingest_keys import note_first_span
from agenttel_server.platform.ingest_stats import ingest_stats
from agenttel_server.platform.telemetry.ingestion import IngestOutcome

logger = logging.getLogger(__name__)

# OtlpRoute lets the OTLP route below take protobuf and gzip bodies as well as JSON.
router = APIRouter(route_class=OtlpRoute)


# --- Request models (simplified / legacy) ---


class Span(BaseModel):
    """A simplified span matching what TelemetryIngestion.ingest_spans expects."""

    service_name: str
    operation_name: str
    trace_id: str = ""
    span_id: str = ""
    parent_span_id: str | None = None
    start_time: str | None = None
    end_time: str | None = None
    duration_ms: float | None = None
    status_code: int | None = None
    attributes: dict[str, object] = Field(default_factory=dict)


class IngestSpansRequest(BaseModel):
    """Request body for /api/ingest/spans."""

    spans: list[Span]


# --- Helper ---


def _service_name_from_kv(attributes: list[OtlpKeyValue]) -> str:
    """Extract ``service.name`` from a typed OTLP key-value attribute list."""
    for kv in attributes:
        if kv.key == "service.name":
            v = kv.value
            return v.string_value or str(v.int_value or "")
    return ""


_OTLP_SPAN_KIND_MAP = {
    0: "UNSPECIFIED",
    1: "INTERNAL",
    2: "SERVER",
    3: "CLIENT",
    4: "PRODUCER",
    5: "CONSUMER",
}


def _nano_to_iso(nano: int) -> str:
    """Convert OTLP nanosecond unix timestamp to ISO 8601 string."""
    if nano <= 0:
        return ""
    return datetime.fromtimestamp(nano / 1_000_000_000, tz=timezone.utc).isoformat()


def _response(outcome: IngestOutcome, total: int) -> dict:
    """Our envelope, plus OTLP's partialSuccess when some spans weren't stored."""
    body: dict = {
        "data": {
            "processed": outcome.accepted,
            "total": total,
            "rejected": outcome.rejected,
            "truncated": outcome.truncated,
        },
        "error": None,
    }
    if outcome.rejected:
        body["partialSuccess"] = {
            "rejectedSpans": outcome.rejected,
            "errorMessage": "spans older than the raw retention were dropped",
        }
    return body


async def _spans_stored(ctx: IngestionContext, accepted: int) -> None:
    """Count the spans; the first ones on a key with a kept copy (the first-app key) discard it."""
    await ingest_stats.record_spans(count=accepted, tenant_id=ctx.tenant_id)
    if accepted and ctx.reveal_pending:
        await note_first_span(ctx.key_id)


# --- Endpoints ---


@router.post("/api/ingest/spans", tags=["ingest"])
async def ingest_spans(
    request: IngestSpansRequest,
    _ctx: IngestionContext = Depends(verify_ingest_api_key),
) -> dict:
    """Simple span ingestion for testing -- accepts a flat list of spans."""
    span_dicts = [s.model_dump() for s in request.spans]
    outcome = await telemetry_ingestion.ingest(span_dicts)
    await _spans_stored(_ctx, outcome.accepted)
    return _response(outcome, len(request.spans))


@router.post("/v1/traces", tags=["otlp"], openapi_extra=PROTOBUF_BODY_DOC)
async def otlp_traces(
    request: ExportTraceServiceRequest,
    _ctx: IngestionContext = Depends(verify_ingest_api_key),
) -> dict:
    """OTLP HTTP receiver -- accepts typed ``ExportTraceServiceRequest`` JSON.

    Extracts ``service.name`` from resource attributes, flattens typed
    ``OtlpSpan`` objects into the dict format ``TelemetryIngestion`` expects,
    and delegates to the ingestion pipeline.
    """
    flat_spans: list[dict[str, object]] = []

    for rs in request.resource_spans:
        service_name = _service_name_from_kv(rs.resource.attributes)
        resource_attributes = resource_as_text(rs.resource.attributes)

        for scope_span in rs.scope_spans:
            for span in scope_span.spans:
                flat: dict[str, object] = {
                    "service_name": service_name,
                    "operation_name": span.name,
                    "trace_id": span.trace_id,
                    "span_id": span.span_id,
                }

                # Parent span ID (critical for trace waterfall)
                if span.parent_span_id:
                    flat["parent_span_id"] = span.parent_span_id

                # Span kind (SERVER, CLIENT, INTERNAL, etc.)
                flat["span_kind"] = _OTLP_SPAN_KIND_MAP.get(span.kind, "INTERNAL")

                # Timestamps (convert nanoseconds to ISO 8601)
                if span.start_time_unix_nano:
                    flat["start_time"] = _nano_to_iso(span.start_time_unix_nano)
                if span.end_time_unix_nano:
                    flat["end_time"] = _nano_to_iso(span.end_time_unix_nano)

                # Duration
                if span.start_time_unix_nano and span.end_time_unix_nano:
                    flat["duration_ms"] = (
                        (span.end_time_unix_nano - span.start_time_unix_nano) / 1_000_000
                    )

                # Status code
                if span.status.code:
                    flat["status_code"] = span.status.code

                # Flatten span attributes to dict
                flat["attributes"] = flat_attributes(span.attributes)
                # Kept for the telemetry store: the resource (service.version,
                # deployment.environment), exceptions and other events, the status
                # message, and the tracestate that carries the sampling threshold.
                flat["resource_attributes"] = resource_attributes
                flat["events"] = [
                    {
                        "name": event.name,
                        "time": _nano_to_iso(event.time_unix_nano),
                        "attributes": flat_attributes(event.attributes),
                    }
                    for event in span.events
                ]
                if span.status.message:
                    flat["status_message"] = span.status.message
                if span.trace_state:
                    flat["trace_state"] = span.trace_state
                flat_spans.append(flat)

    outcome = await telemetry_ingestion.ingest(flat_spans)
    await _spans_stored(_ctx, outcome.accepted)
    logger.info(
        "OTLP /v1/traces: received %d resource_spans, %d spans, stored %d, rejected %d",
        len(request.resource_spans),
        len(flat_spans),
        outcome.accepted,
        outcome.rejected,
    )
    return _response(outcome, len(flat_spans))
