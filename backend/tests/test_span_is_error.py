"""span_is_error: OTLP status first, then HTTP status by span kind; legacy HTTP codes >= 400 fail."""

from __future__ import annotations

import pytest

from agenttel_server.platform.telemetry.errors import span_is_error


def _span(status=None, kind=None, http=None, legacy_http=None) -> dict:
    span: dict = {"service_name": "svc", "operation_name": "op", "attributes": {}}
    if status is not None:
        span["status_code"] = status
    if kind is not None:
        span["span_kind"] = kind
    if http is not None:
        span["attributes"]["http.response.status_code"] = http
    if legacy_http is not None:
        span["attributes"]["http.status_code"] = legacy_http
    return span


@pytest.mark.parametrize(("span", "expected"), [
    # OTLP status decides when it is set
    (_span(status=2), True),
    (_span(status=2, kind="SERVER", http=200), True),
    (_span(status=1, kind="SERVER", http=503), False),  # explicit OK wins
    (_span(status="STATUS_CODE_ERROR"), True),
    (_span(status="STATUS_CODE_OK", kind="CLIENT", http=500), False),
    (_span(status="2"), True),
    # status UNSET or absent: HTTP status by span kind
    (_span(status=0, kind="SERVER", http=503), True),
    (_span(kind="SERVER", http=500), True),
    (_span(kind="SERVER", http=404), False),  # 4xx is the caller's fault on a server
    (_span(kind="CLIENT", http=404), True),
    (_span(kind="CLIENT", http=503), True),
    (_span(kind="CLIENT", http=200), False),
    (_span(kind=3, http=429), True),  # numeric kind
    (_span(kind="INTERNAL", http=502), True),
    (_span(kind="SERVER", legacy_http=503), True),  # legacy attribute name
    (_span(kind="SERVER", http="500"), True),  # string-encoded int
    # nothing to go on
    (_span(), False),
    (_span(status=0), False),
    (_span(kind="SERVER"), False),
    ({"service_name": "svc", "operation_name": "op"}, False),  # no attributes at all
    (_span(status="garbage", kind="SERVER", http=200), False),
])
def test_span_is_error(span, expected):
    assert span_is_error(span) is expected


@pytest.mark.parametrize(("http_code", "expected"), [
    (200, False), (302, False), (400, True), (404, True), (500, True), (503, True),
])
def test_legacy_flat_spans_count_400_and_up_as_errors(http_code, expected):
    """Flat spans (demo seed, /api/ingest/spans) put the HTTP code in status_code; >= 400 stays an error."""
    span = {
        "service_name": "payment-service",
        "operation_name": "POST /charge",
        "status_code": http_code,
        "duration_ms": 120.0,
        "attributes": {"agenttel.baseline.error_rate": 0.01, "agenttel.topology.tier": "critical"},
    }
    assert span_is_error(span) is expected
