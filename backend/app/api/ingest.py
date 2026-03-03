"""Telemetry ingestion endpoints.

Two endpoints:
  POST /v1/traces  — OTLP-style HTTP receiver (simplified span JSON)
  POST /api/ingest/spans — convenience endpoint for easy testing
"""

from __future__ import annotations

import logging

from fastapi import APIRouter
from pydantic import BaseModel, Field

from app.data.ingestion import telemetry_ingestion

logger = logging.getLogger(__name__)

router = APIRouter()


# --- Request models ---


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


class OtlpResourceSpans(BaseModel):
    """Simplified OTLP-style resource span wrapper."""

    resource: dict[str, object] = Field(default_factory=dict)
    scope_spans: list[dict[str, object]] = Field(default_factory=list)


class OtlpTracesRequest(BaseModel):
    """Simplified OTLP ExportTraceServiceRequest."""

    resource_spans: list[OtlpResourceSpans] = Field(default_factory=list)


# --- Endpoints ---


@router.post("/api/ingest/spans", tags=["ingest"])
async def ingest_spans(request: IngestSpansRequest) -> dict:
    """Simple span ingestion for testing — accepts a flat list of spans."""
    span_dicts = [s.model_dump() for s in request.spans]
    processed = await telemetry_ingestion.ingest_spans(span_dicts)
    return {
        "data": {"processed": processed, "total": len(request.spans)},
        "error": None,
    }


@router.post("/v1/traces", tags=["otlp"])
async def otlp_traces(request: OtlpTracesRequest) -> dict:
    """OTLP HTTP receiver — accepts simplified ExportTraceServiceRequest JSON.

    Extracts service_name from resource attributes, then flattens
    scope_spans into the format TelemetryIngestion expects.
    """
    flat_spans: list[dict[str, object]] = []

    for rs in request.resource_spans:
        # Extract service name from resource attributes
        res_attrs = rs.resource.get("attributes", {})
        service_name = ""
        if isinstance(res_attrs, dict):
            service_name = str(res_attrs.get("service.name", ""))
        elif isinstance(res_attrs, list):
            # OTLP key-value list format
            for kv in res_attrs:
                if isinstance(kv, dict) and kv.get("key") == "service.name":
                    val = kv.get("value", {})
                    service_name = str(
                        val.get("stringValue", val) if isinstance(val, dict) else val
                    )
                    break

        for scope_span in rs.scope_spans:
            raw_spans = scope_span.get("spans", [])
            if not isinstance(raw_spans, list):
                continue
            for span in raw_spans:
                if not isinstance(span, dict):
                    continue

                # Build flat span dict for TelemetryIngestion
                flat: dict[str, object] = {
                    "service_name": service_name,
                    "operation_name": str(span.get("name", "")),
                    "trace_id": str(span.get("traceId", span.get("trace_id", ""))),
                    "span_id": str(span.get("spanId", span.get("span_id", ""))),
                }

                # Duration
                start = span.get("startTimeUnixNano", span.get("start_time_unix_nano"))
                end = span.get("endTimeUnixNano", span.get("end_time_unix_nano"))
                if start is not None and end is not None:
                    flat["duration_ms"] = (int(end) - int(start)) / 1_000_000

                # Status code
                status = span.get("status", {})
                if isinstance(status, dict):
                    code = status.get("code", status.get("statusCode"))
                    if code is not None:
                        flat["status_code"] = int(code)

                # Merge span attributes
                span_attrs = span.get("attributes", {})
                merged_attrs: dict[str, object] = {}
                if isinstance(span_attrs, dict):
                    merged_attrs = dict(span_attrs)
                elif isinstance(span_attrs, list):
                    for kv in span_attrs:
                        if isinstance(kv, dict) and "key" in kv:
                            val = kv.get("value", {})
                            merged_attrs[kv["key"]] = (
                                val.get("stringValue", val.get("intValue", val.get("doubleValue", val)))
                                if isinstance(val, dict)
                                else val
                            )

                flat["attributes"] = merged_attrs
                flat_spans.append(flat)

    processed = await telemetry_ingestion.ingest_spans(flat_spans)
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
