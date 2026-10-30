"""HTTP answers for telemetry errors, in one place so no route handles them itself.

    TelemetryStoreUnavailableError ──▶ 503, with Retry-After on ingest routes (exporters retry)
    TelemetryQueryLimitError ────────▶ 422 (the query was too expensive; narrow it)
    TelemetryRequestError ───────────▶ 400 (over a limit, or a bad range)
    an ingest body that fails validation ──▶ 400, as OTLP/HTTP requires (not retried);
                                             FastAPI's 422 on every other route
"""

from __future__ import annotations

import math
from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from agenttel_server.middleware.load_shedding import INGEST_PATH_PREFIXES
from agenttel_server.platform.telemetry_store.base import (
    TelemetryQueryLimitError,
    TelemetryRequestError,
    TelemetryStoreUnavailableError,
)

RETRY_AFTER_SECONDS = "5"


def _error(status: int, message: str, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse(status_code=status, content={"data": None, "error": message}, headers=headers)


async def _unavailable(request: Request, exc: Exception) -> JSONResponse:
    headers = (
        {"Retry-After": RETRY_AFTER_SECONDS}
        if request.url.path.startswith(INGEST_PATH_PREFIXES) else None
    )
    return _error(503, "Telemetry store unavailable; try again shortly", headers)


async def _query_limit(request: Request, exc: Exception) -> JSONResponse:
    return _error(422, "Query too expensive for the telemetry store; narrow the time range or filters")


async def _bad_request(request: Request, exc: Exception) -> JSONResponse:
    return _error(400, str(exc))


def _json_safe(value: Any) -> Any:
    """``value`` with non-finite floats as text."""
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


async def _invalid_body(request: Request, exc: RequestValidationError) -> JSONResponse:
    if not request.url.path.startswith(INGEST_PATH_PREFIXES):
        # The error echoes its input, and a body's 1e999 is Infinity, which JSON can't say.
        return JSONResponse(status_code=422, content={"detail": jsonable_encoder(_json_safe(exc.errors()))})
    errors = exc.errors()
    first = errors[0] if errors else {}
    where = ".".join(str(part) for part in first.get("loc", ()))
    return _error(400, f"Invalid request body: {first.get('msg', 'unreadable')} ({where})")


def register_telemetry_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(TelemetryStoreUnavailableError, _unavailable)
    app.add_exception_handler(TelemetryQueryLimitError, _query_limit)
    app.add_exception_handler(TelemetryRequestError, _bad_request)
    app.add_exception_handler(RequestValidationError, _invalid_body)
