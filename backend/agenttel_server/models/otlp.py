"""Full OTLP Pydantic models for typed telemetry ingestion.

Covers traces, metrics, and logs following the OpenTelemetry Protocol
JSON specification.  Uses camelCase aliases so payloads sent by
OTLP-compliant exporters are accepted without transformation.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

# -- Shared primitives --


class OtlpAnyValue(BaseModel):
    """OTLP AnyValue — a polymorphic wrapper around scalar / composite values."""

    string_value: str | None = Field(None, alias="stringValue")
    int_value: int | None = Field(None, alias="intValue")
    double_value: float | None = Field(None, alias="doubleValue")
    bool_value: bool | None = Field(None, alias="boolValue")
    bytes_value: str | None = Field(None, alias="bytesValue")  # base64 in OTLP/JSON
    array_value: OtlpArrayValue | None = Field(None, alias="arrayValue")
    kvlist_value: OtlpKvlistValue | None = Field(None, alias="kvlistValue")

    model_config = {"populate_by_name": True}


class OtlpArrayValue(BaseModel):
    """OTLP ArrayValue — ordered list of AnyValue."""

    values: list[OtlpAnyValue] = []


class OtlpKvlistValue(BaseModel):
    """OTLP KeyValueList — ordered list of key-value pairs."""

    values: list[OtlpKeyValue] = []


class OtlpKeyValue(BaseModel):
    """OTLP KeyValue — a single attribute key with its AnyValue."""

    key: str
    value: OtlpAnyValue = Field(default_factory=OtlpAnyValue)


class OtlpResource(BaseModel):
    """OTLP Resource — describes the entity producing telemetry."""

    attributes: list[OtlpKeyValue] = []


class OtlpInstrumentationScope(BaseModel):
    """OTLP InstrumentationScope — identifies the instrumentation library."""

    name: str = ""
    version: str = ""


# -- Traces --


class OtlpSpanEvent(BaseModel):
    """OTLP Span Event — a time-stamped annotation on a span."""

    time_unix_nano: int = Field(0, alias="timeUnixNano")
    name: str = ""
    attributes: list[OtlpKeyValue] = []

    model_config = {"populate_by_name": True}


class OtlpSpanLink(BaseModel):
    """OTLP Span Link — a reference to another span."""

    trace_id: str = Field("", alias="traceId")
    span_id: str = Field("", alias="spanId")
    attributes: list[OtlpKeyValue] = []

    model_config = {"populate_by_name": True}


class OtlpSpanStatus(BaseModel):
    """OTLP Span Status — indicates success / error."""

    code: int = 0
    message: str = ""


class OtlpSpan(BaseModel):
    """OTLP Span — a single unit of work within a trace."""

    trace_id: str = Field("", alias="traceId")
    span_id: str = Field("", alias="spanId")
    parent_span_id: str = Field("", alias="parentSpanId")
    trace_state: str = Field("", alias="traceState")  # W3C tracestate; carries the OTel sampling threshold
    name: str = ""
    kind: int = 0
    start_time_unix_nano: int = Field(0, alias="startTimeUnixNano")
    end_time_unix_nano: int = Field(0, alias="endTimeUnixNano")
    attributes: list[OtlpKeyValue] = []
    events: list[OtlpSpanEvent] = []
    links: list[OtlpSpanLink] = []
    status: OtlpSpanStatus = Field(default_factory=OtlpSpanStatus)

    model_config = {"populate_by_name": True}


class OtlpScopeSpans(BaseModel):
    """OTLP ScopeSpans — spans grouped by instrumentation scope."""

    scope: OtlpInstrumentationScope | None = None
    spans: list[OtlpSpan] = []


class OtlpResourceSpans(BaseModel):
    """OTLP ResourceSpans — spans grouped by originating resource."""

    resource: OtlpResource = Field(default_factory=OtlpResource)
    scope_spans: list[OtlpScopeSpans] = Field(default_factory=list, alias="scopeSpans")

    model_config = {"populate_by_name": True}


class ExportTraceServiceRequest(BaseModel):
    """OTLP ExportTraceServiceRequest — top-level trace export payload."""

    resource_spans: list[OtlpResourceSpans] = Field(
        default_factory=list, alias="resourceSpans",
    )

    model_config = {"populate_by_name": True}


# -- Metrics --


class OtlpNumberDataPoint(BaseModel):
    """OTLP NumberDataPoint — a single gauge or sum data point."""

    start_time_unix_nano: int = Field(0, alias="startTimeUnixNano")
    time_unix_nano: int = Field(0, alias="timeUnixNano")
    as_double: float | None = Field(None, alias="asDouble")
    as_int: int | None = Field(None, alias="asInt")
    attributes: list[OtlpKeyValue] = []

    model_config = {"populate_by_name": True}


class OtlpGauge(BaseModel):
    """OTLP Gauge — a metric with instantaneous values."""

    data_points: list[OtlpNumberDataPoint] = Field(
        default_factory=list, alias="dataPoints",
    )

    model_config = {"populate_by_name": True}


class OtlpSum(BaseModel):
    """OTLP Sum — a monotonic or non-monotonic cumulative metric."""

    data_points: list[OtlpNumberDataPoint] = Field(
        default_factory=list, alias="dataPoints",
    )
    aggregation_temporality: int = Field(0, alias="aggregationTemporality")
    is_monotonic: bool = Field(False, alias="isMonotonic")

    model_config = {"populate_by_name": True}


class OtlpHistogramDataPoint(BaseModel):
    """OTLP HistogramDataPoint — a single histogram observation."""

    start_time_unix_nano: int = Field(0, alias="startTimeUnixNano")
    time_unix_nano: int = Field(0, alias="timeUnixNano")
    count: int = 0
    sum: float | None = None
    bucket_counts: list[int] = Field(default_factory=list, alias="bucketCounts")
    explicit_bounds: list[float] = Field(default_factory=list, alias="explicitBounds")
    attributes: list[OtlpKeyValue] = []

    model_config = {"populate_by_name": True}


class OtlpHistogram(BaseModel):
    """OTLP Histogram — a distribution metric."""

    data_points: list[OtlpHistogramDataPoint] = Field(
        default_factory=list, alias="dataPoints",
    )
    aggregation_temporality: int = Field(0, alias="aggregationTemporality")

    model_config = {"populate_by_name": True}


class OtlpMetric(BaseModel):
    """OTLP Metric — a named metric with one of gauge/sum/histogram data."""

    name: str = ""
    description: str = ""
    unit: str = ""
    gauge: OtlpGauge | None = None
    sum: OtlpSum | None = None
    histogram: OtlpHistogram | None = None


class OtlpScopeMetrics(BaseModel):
    """OTLP ScopeMetrics — metrics grouped by instrumentation scope."""

    scope: OtlpInstrumentationScope | None = None
    metrics: list[OtlpMetric] = []


class OtlpResourceMetrics(BaseModel):
    """OTLP ResourceMetrics — metrics grouped by originating resource."""

    resource: OtlpResource = Field(default_factory=OtlpResource)
    scope_metrics: list[OtlpScopeMetrics] = Field(
        default_factory=list, alias="scopeMetrics",
    )

    model_config = {"populate_by_name": True}


class ExportMetricsServiceRequest(BaseModel):
    """OTLP ExportMetricsServiceRequest — top-level metrics export payload."""

    resource_metrics: list[OtlpResourceMetrics] = Field(
        default_factory=list, alias="resourceMetrics",
    )

    model_config = {"populate_by_name": True}


# -- Logs --


class OtlpLogRecord(BaseModel):
    """OTLP LogRecord — a single log entry."""

    time_unix_nano: int = Field(0, alias="timeUnixNano")
    # When the collector saw it: the only time the k8sobjects receiver sets.
    observed_time_unix_nano: int = Field(0, alias="observedTimeUnixNano")
    severity_number: int = Field(0, alias="severityNumber")
    severity_text: str = Field("", alias="severityText")
    body: OtlpAnyValue | None = None
    attributes: list[OtlpKeyValue] = []
    trace_id: str = Field("", alias="traceId")
    span_id: str = Field("", alias="spanId")

    model_config = {"populate_by_name": True}


class OtlpScopeLogs(BaseModel):
    """OTLP ScopeLogs — log records grouped by instrumentation scope."""

    scope: OtlpInstrumentationScope | None = None
    log_records: list[OtlpLogRecord] = Field(
        default_factory=list, alias="logRecords",
    )

    model_config = {"populate_by_name": True}


class OtlpResourceLogs(BaseModel):
    """OTLP ResourceLogs — log records grouped by originating resource."""

    resource: OtlpResource = Field(default_factory=OtlpResource)
    scope_logs: list[OtlpScopeLogs] = Field(
        default_factory=list, alias="scopeLogs",
    )

    model_config = {"populate_by_name": True}


class ExportLogsServiceRequest(BaseModel):
    """OTLP ExportLogsServiceRequest — top-level logs export payload."""

    resource_logs: list[OtlpResourceLogs] = Field(
        default_factory=list, alias="resourceLogs",
    )

    model_config = {"populate_by_name": True}


# -- Resolve forward references for circular OtlpAnyValue <-> OtlpKeyValue --
OtlpAnyValue.model_rebuild()
OtlpArrayValue.model_rebuild()
OtlpKvlistValue.model_rebuild()
OtlpKeyValue.model_rebuild()
