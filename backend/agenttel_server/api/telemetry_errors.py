"""HTTP answers for telemetry errors, in one place so no route handles them itself.

    TelemetryStoreUnavailableError ──▶ 503, with Retry-After on ingest routes (exporters retry)
    TelemetryQueryLimitError ────────▶ 422 (the query was too expensive; narrow it)
    TelemetryRequestError ───────────▶ 400 (over a limit, or a bad range)
    DrillRequestError ───────────────▶ 422 (a drill-down's pin no chart sent, or a stale one)
    DrillBusyError ──────────────────▶ 429 + Retry-After (too many raw drill-down reads at once)
    an ingest body that fails validation ──▶ 400, as OTLP/HTTP requires (not retried);
                                             FastAPI's 422 on every other route, without
                                             what was sent
"""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from agenttel_server.middleware.load_shedding import INGEST_PATH_PREFIXES
from agenttel_server.platform.drill import DrillBusyError, DrillRequestError
from agenttel_server.platform.telemetry_store.base import (
    TelemetryQueryLimitError,
    TelemetryRequestError,
    TelemetryStoreUnavailableError,
)

RETRY_AFTER_SECONDS = "5"
# What the telemetry store's 503 says, everywhere it is sent: this module's handler, and the routes that answer the
# store not answering themselves (report, services, slos)
STORE_NOT_ANSWERING = "The telemetry store isn't answering."


def _error(status: int, message: str, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse(status_code=status, content={"data": None, "error": message}, headers=headers)


async def _unavailable(request: Request, exc: Exception) -> JSONResponse:
    headers = (
        {"Retry-After": RETRY_AFTER_SECONDS}
        if request.url.path.startswith(INGEST_PATH_PREFIXES) else None
    )
    return _error(503, STORE_NOT_ANSWERING, headers)


async def _query_limit(request: Request, exc: Exception) -> JSONResponse:
    return _error(422, "Query too expensive for the telemetry store; narrow the time range or filters")


async def _bad_request(request: Request, exc: Exception) -> JSONResponse:
    return _error(400, str(exc))


async def _bad_pin(request: Request, exc: Exception) -> JSONResponse:
    return JSONResponse(status_code=422, content={"detail": str(exc)})


async def _drill_busy(request: Request, exc: Exception) -> JSONResponse:
    return _error(429, str(exc), {"Retry-After": str(DrillBusyError.retry_after)})


def _without_input(error: dict) -> dict:
    """A validation error without ``input``: half a surrogate pair or NaN there can't be rendered, and it can hold a password."""
    shown = {key: value for key, value in error.items() if key != "input"}
    shown["loc"] = [  # a key in the body can be half a surrogate pair too
        part.encode("utf-8", "replace").decode() if isinstance(part, str) else part for part in error.get("loc", ())
    ]
    return shown


async def _invalid_body(request: Request, exc: RequestValidationError) -> JSONResponse:
    if not request.url.path.startswith(INGEST_PATH_PREFIXES):
        return JSONResponse(
            status_code=422, content={"detail": jsonable_encoder([_without_input(error) for error in exc.errors()])},
        )
    errors = exc.errors()
    first = errors[0] if errors else {}
    where = ".".join(str(part) for part in first.get("loc", ()))
    return _error(400, f"Invalid request body: {first.get('msg', 'unreadable')} ({where})")


def register_telemetry_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(TelemetryStoreUnavailableError, _unavailable)
    app.add_exception_handler(TelemetryQueryLimitError, _query_limit)
    app.add_exception_handler(TelemetryRequestError, _bad_request)
    app.add_exception_handler(DrillRequestError, _bad_pin)
    app.add_exception_handler(DrillBusyError, _drill_busy)
    app.add_exception_handler(RequestValidationError, _invalid_body)
