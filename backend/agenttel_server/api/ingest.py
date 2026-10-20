"""Telemetry ingestion endpoints.

Three trace endpoints:
  POST /v1/traces            — Typed OTLP HTTP receiver (full Pydantic models)
  POST /api/ingest/spans     — Convenience endpoint for easy testing (flat spans)
  POST /api/ingest/spans/raw — Legacy simplified OTLP (backward compat)

All trace endpoints require ``X-AgentTel-API-Key`` authentication when
``auth_enabled=True``.  When auth is disabled (default for development),
requests are accepted without a key and scoped to the ``"default"`` tenant.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from agenttel_server.api.otlp_codec import PROTOBUF_BODY_DOC, OtlpRoute
from agenttel_server.data.ingestion import telemetry_ingestion
from agenttel_server.middleware.ingest_auth import IngestionContext, verify_ingest_api_key
from agenttel_server.models.otlp import ExportTraceServiceRequest, OtlpKeyValue
from agenttel_server.platform.ingest_stats import ingest_stats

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


def _attrs_to_flat(attributes: list[OtlpKeyValue]) -> dict[str, object]:
    """Convert typed OTLP key-value list to a flat dict for TelemetryIngestion."""
    flat: dict[str, object] = {}
    for kv in attributes:
        v = kv.value
        if v.string_value is not None:
            flat[kv.key] = v.string_value
        elif v.int_value is not None:
            flat[kv.key] = v.int_value
        elif v.double_value is not None:
            flat[kv.key] = v.double_value
        elif v.bool_value is not None:
            flat[kv.key] = v.bool_value
        elif v.array_value is not None:
            flat[kv.key] = [
                av.string_value or av.int_value or av.double_value or av.bool_value
                for av in v.array_value.values
            ]
        else:
            flat[kv.key] = None
    return flat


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


# --- Endpoints ---


@router.post("/api/ingest/spans", tags=["ingest"])
async def ingest_spans(
    request: IngestSpansRequest,
    _ctx: IngestionContext = Depends(verify_ingest_api_key),
) -> dict:
    """Simple span ingestion for testing -- accepts a flat list of spans."""
    span_dicts = [s.model_dump() for s in request.spans]
    processed = await telemetry_ingestion.ingest_spans(span_dicts)
    await ingest_stats.record_spans(count=processed, tenant_id=_ctx.tenant_id)
    return {
        "data": {"processed": processed, "total": len(request.spans)},
        "error": None,
    }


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
                flat["attributes"] = _attrs_to_flat(span.attributes)
                flat_spans.append(flat)

    processed = await telemetry_ingestion.ingest_spans(flat_spans)
    await ingest_stats.record_spans(count=processed, tenant_id=_ctx.tenant_id)
    logger.info(
        "OTLP /v1/traces: received %d resource_spans, %d spans, processed %d",
        len(request.resource_spans),
        len(flat_spans),
        processed,
    )
    return {
        "data": {"processed": processed, "total": len(flat_spans)},
        "error": None,
    }
