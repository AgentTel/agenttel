"""One answer for odd input anywhere in the app, so no route has to think of it.

    a value Postgres can't hold or read ──▶ 422 invalid_input, without the raw message
    NUL in a path ────────────────────────▶ 404: Postgres text can't hold it, so nothing can have that name
    NUL in a query ───────────────────────▶ 422 invalid_input
    ingest ───────────────────────────────▶ untouched: an exporter retries on 5xx and drops on 400, and
                                            its bodies have their own limits (telemetry_errors.py)

asyncpg raises two errors named ``DataError``: one when it can't encode an argument
(half a surrogate pair, text for a number), and the class of Postgres's own data errors,
``CharacterNotInRepertoireError`` among them (a NUL in text). Their messages quote the
value, so neither the answer nor the log repeats them.
"""

from __future__ import annotations

import logging

from asyncpg.exceptions import DataError as PostgresDataError
from asyncpg.exceptions._base import DataError as InvalidArgumentError
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from agenttel_server.middleware.load_shedding import INGEST_PATH_PREFIXES

logger = logging.getLogger(__name__)

INVALID_INPUT_MESSAGE = "This request holds a value that can't be stored or read"
_NUL_IN_QUERY = (b"%00", b"\x00")


def _invalid_input() -> JSONResponse:
    return JSONResponse(status_code=422, content={
        "data": None,
        "error": {"code": "invalid_input", "message": INVALID_INPUT_MESSAGE},
        "detail": INVALID_INPUT_MESSAGE,
    })


async def _odd_value(request: Request, exc: Exception) -> JSONResponse:
    if request.url.path.startswith(INGEST_PATH_PREFIXES):
        raise exc  # as it was: an exporter retries a 5xx
    logger.warning("Refused a value Postgres can't hold or read: %s on %s", type(exc).__name__, request.method)
    return _invalid_input()


class RefuseNulInUrl:
    """A NUL in the path or query never reaches a route: Postgres text can't hold it."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"].startswith(INGEST_PATH_PREFIXES):
            await self._app(scope, receive, send)
            return
        if "\x00" in scope["path"]:
            response = JSONResponse(status_code=404, content={"data": None, "error": "Not found", "detail": "Not found"})
        elif any(nul in scope["query_string"] for nul in _NUL_IN_QUERY):
            response = _invalid_input()
        else:
            await self._app(scope, receive, send)
            return
        await response(scope, receive, send)


def register_odd_input_handlers(app: FastAPI) -> None:
    app.add_exception_handler(PostgresDataError, _odd_value)
    app.add_exception_handler(InvalidArgumentError, _odd_value)
