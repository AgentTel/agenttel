"""Write the OTLP fixtures: each signal as protobuf (.pb) and as OTLP/JSON (.json).

Both encodings come from one description below, built independently: the .pb
through the official proto classes, the .json by hand in the OTLP/JSON shape
(hex ids, lowerCamelCase names, integer enums). Run from backend/:

    python tests/fixtures/otlp/make_fixtures.py
"""

from __future__ import annotations

import json
from pathlib import Path

from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.proto.common.v1.common_pb2 import AnyValue, KeyValue
from opentelemetry.proto.logs.v1.logs_pb2 import LogRecord, ResourceLogs, ScopeLogs
from opentelemetry.proto.metrics.v1.metrics_pb2 import (
    Gauge,
    Metric,
    NumberDataPoint,
    ResourceMetrics,
    ScopeMetrics,
    Sum,
)
from opentelemetry.proto.resource.v1.resource_pb2 import Resource
from opentelemetry.proto.trace.v1.trace_pb2 import ResourceSpans, ScopeSpans, Span, Status

HERE = Path(__file__).parent
SERVICE = "fixture-svc"
T0 = 1_767_225_600_000_000_000  # 2026-01-01T00:00:00Z in ns
TRACE_ID = bytes.fromhex("5b8efff798038103d269b633813fc60c")
SPANS = [
    # name, span id, parent, kind, status code, http status, duration ms
    ("GET /orders", "eee19b7ec3c1b174", "", 2, 0, 200, 12),
    ("GET /orders/{id}", "eee19b7ec3c1b175", "eee19b7ec3c1b174", 2, 2, 503, 40),
]


def _kv(key: str, value: str | int) -> KeyValue:
    if isinstance(value, int):
        return KeyValue(key=key, value=AnyValue(int_value=value))
    return KeyValue(key=key, value=AnyValue(string_value=value))


def _resource() -> Resource:
    return Resource(attributes=[_kv("service.name", SERVICE)])


def _resource_json() -> dict:
    return {"attributes": [{"key": "service.name", "value": {"stringValue": SERVICE}}]}


def traces() -> tuple[ExportTraceServiceRequest, dict]:
    pb_spans, json_spans = [], []
    for name, span_id, parent, kind, code, http, ms in SPANS:
        start, end = T0, T0 + ms * 1_000_000
        pb_spans.append(Span(
            trace_id=TRACE_ID, span_id=bytes.fromhex(span_id),
            parent_span_id=bytes.fromhex(parent) if parent else b"",
            name=name, kind=kind, start_time_unix_nano=start, end_time_unix_nano=end,
            attributes=[_kv("http.response.status_code", http)],
            status=Status(code=code),
        ))
        span = {
            "traceId": TRACE_ID.hex(), "spanId": span_id, "name": name, "kind": kind,
            "startTimeUnixNano": str(start), "endTimeUnixNano": str(end),
            "attributes": [{"key": "http.response.status_code", "value": {"intValue": str(http)}}],
            "status": {"code": code} if code else {},
        }
        if parent:
            span["parentSpanId"] = parent
        json_spans.append(span)
    pb = ExportTraceServiceRequest(resource_spans=[
        ResourceSpans(resource=_resource(), scope_spans=[ScopeSpans(spans=pb_spans)]),
    ])
    js = {"resourceSpans": [{"resource": _resource_json(), "scopeSpans": [{"spans": json_spans}]}]}
    return pb, js


def metrics() -> tuple[ExportMetricsServiceRequest, dict]:
    pb = ExportMetricsServiceRequest(resource_metrics=[ResourceMetrics(
        resource=_resource(),
        scope_metrics=[ScopeMetrics(metrics=[
            Metric(name="cpu.utilization", gauge=Gauge(data_points=[
                NumberDataPoint(time_unix_nano=T0, as_double=75.5),
            ])),
            Metric(name="http.server.requests", sum=Sum(data_points=[
                NumberDataPoint(time_unix_nano=T0, as_int=42),
            ])),
        ])],
    )])
    js = {"resourceMetrics": [{
        "resource": _resource_json(),
        "scopeMetrics": [{"metrics": [
            {"name": "cpu.utilization", "gauge": {"dataPoints": [
                {"timeUnixNano": str(T0), "asDouble": 75.5},
            ]}},
            {"name": "http.server.requests", "sum": {"dataPoints": [
                {"timeUnixNano": str(T0), "asInt": "42"},
            ]}},
        ]}],
    }]}
    return pb, js


def logs() -> tuple[ExportLogsServiceRequest, dict]:
    pb = ExportLogsServiceRequest(resource_logs=[ResourceLogs(
        resource=_resource(),
        scope_logs=[ScopeLogs(log_records=[LogRecord(
            time_unix_nano=T0, severity_number=17, severity_text="ERROR",
            body=AnyValue(string_value="payment declined"),
            trace_id=TRACE_ID, span_id=bytes.fromhex(SPANS[1][1]),
        )])],
    )])
    js = {"resourceLogs": [{
        "resource": _resource_json(),
        "scopeLogs": [{"logRecords": [{
            "timeUnixNano": str(T0), "severityNumber": 17, "severityText": "ERROR",
            "body": {"stringValue": "payment declined"},
            "traceId": TRACE_ID.hex(), "spanId": SPANS[1][1],
        }]}],
    }]}
    return pb, js


def main() -> None:
    for name, build in (("traces_min", traces), ("metrics_min", metrics), ("logs_min", logs)):
        pb, js = build()
        (HERE / f"{name}.pb").write_bytes(pb.SerializeToString())
        (HERE / f"{name}.json").write_text(json.dumps(js, indent=2) + "\n")
        print(f"wrote {name}.pb and {name}.json")


if __name__ == "__main__":
    main()
