"""When a span counts as an error, per the OpenTelemetry semantic conventions.

One rule for every ingest path:

    status_code ≥ 100 ──▶ legacy flat span: an HTTP code; ≥ 400 is an error
    status ERROR (2) ───▶ error
    status OK (1) ──────▶ not an error, whatever the HTTP code
    status UNSET (0) / absent, with an HTTP status attribute:
        CLIENT span ───▶ 4xx and 5xx are errors
        other spans ───▶ 5xx is an error (4xx is the caller's fault)
    nothing to go on ───▶ not an error

Flat spans built by ``/api/ingest/spans`` and the demo seed carry an HTTP code
in ``status_code`` (e.g. 200, 500); OTLP spans carry the status enum there.
OTLP never uses values ≥ 100, so the two can't be confused.
"""

from __future__ import annotations

from collections.abc import Mapping

STATUS_UNSET, STATUS_OK, STATUS_ERROR = 0, 1, 2

_STATUS_NAMES = {
    "STATUS_CODE_UNSET": STATUS_UNSET, "UNSET": STATUS_UNSET,
    "STATUS_CODE_OK": STATUS_OK, "OK": STATUS_OK,
    "STATUS_CODE_ERROR": STATUS_ERROR, "ERROR": STATUS_ERROR,
}
_CLIENT_KINDS = {"CLIENT", "SPAN_KIND_CLIENT", 3}
_HTTP_STATUS_ATTRIBUTES = ("http.response.status_code", "http.status_code")  # current, legacy


def _as_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _http_status(span: Mapping[str, object]) -> int | None:
    attributes = span.get("attributes")
    if not isinstance(attributes, Mapping):
        return None
    for name in _HTTP_STATUS_ATTRIBUTES:
        code = _as_int(attributes.get(name))
        if code is not None:
            return code
    return None


def span_is_error(span: Mapping[str, object]) -> bool:
    """True when the span failed (see the module docstring for the rule)."""
    raw = span.get("status_code")
    code = _as_int(raw)
    if code is None and isinstance(raw, str):
        code = _STATUS_NAMES.get(raw.strip().upper())

    if code is not None and code >= 100:
        return code >= 400
    if code == STATUS_ERROR:
        return True
    if code == STATUS_OK:
        return False

    http = _http_status(span)
    if http is None:
        return False
    if span.get("span_kind") in _CLIENT_KINDS:
        return http >= 400
    return http >= 500


def otel_status_code(value: object) -> int:
    """The OTel status code to store: 0 unset, 1 ok, 2 error.

    Accepts the enum (number or name) and the legacy flat spans' HTTP codes,
    which become ok or error by the same >= 400 rule as ``span_is_error``.
    """
    code = _as_int(value)
    if code is None and isinstance(value, str):
        code = _STATUS_NAMES.get(value.strip().upper())
    if code is None:
        return STATUS_UNSET
    if code >= 100:
        return STATUS_ERROR if code >= 400 else STATUS_OK
    return code if code in (STATUS_UNSET, STATUS_OK, STATUS_ERROR) else STATUS_UNSET
