"""One answer for odd input anywhere in the app, so no route has to think of it.

    half a surrogate pair in a JSON body ──▶ 422 invalid_input, before a route can keep it or repeat it
    a JSON body over MAX_BODY_BYTES ───────▶ 413, without reading the rest (MAX_ACCOUNT_BODY_BYTES where accounts are)
    a value Postgres can't encode or read ─▶ 422 invalid_input, without the raw message
    NUL in a path ─────────────────────────▶ 404: Postgres text can't hold it, so nothing can have that name
    NUL in a query ────────────────────────▶ 422 invalid_input
    a tool's arguments on POST /mcp ───────▶ JSON-RPC -32602 with the same sentence (holds_odd_value): a
                                             tool isn't a route, so its handler's errors can't reach these handlers
    ingest ────────────────────────────────▶ untouched: an exporter retries on 5xx and drops on 400, and
                                             its bodies have their own limits (telemetry_errors.py)

Only encoding and format errors are the caller's. DivisionByZero, a numeric overflow, or an
argument of the wrong type on valid input is a bug on this side: it stays a 500, so it
raises an alert. A route whose body can hold the wrong type checks it itself.

asyncpg raises ``DataError`` itself when it can't encode an argument, with what went wrong
as its ``__cause__``. It is also the class of Postgres's own data errors,
``CharacterNotInRepertoireError`` (a NUL in text) and ``DivisionByZeroError`` among them, so
each error this file answers for is named. Their messages quote the value, so neither the
answer nor the log repeats them.

A failed cast can be this side's own, on a request that holds nothing odd (a stored text cast
to a time, say), and nothing here can tell. It gets the 422 either way, and is logged at ERROR
with the route, so a bug still raises an alert. Text that can't be encoded came from a value:
that stays a warning.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re

from asyncpg.exceptions import (
    CharacterNotInRepertoireError,
    DataError,
    DatetimeFieldOverflowError,
    InvalidBinaryRepresentationError,
    InvalidDatetimeFormatError,
    InvalidTextRepresentationError,
    UntranslatableCharacterError,
)
from asyncpg.exceptions._base import (
    DataError as InvalidArgumentError,  # the same name, for a client-side refusal
)
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from agenttel_server.middleware.load_shedding import INGEST_PATH_PREFIXES

logger = logging.getLogger(__name__)

INVALID_INPUT_MESSAGE = "This request holds a value that can't be stored or read"
_NUL_IN_QUERY = (b"%00", b"\x00")
_ENCODING_AND_FORMAT_ERRORS = (
    CharacterNotInRepertoireError,
    UntranslatableCharacterError,
    InvalidTextRepresentationError,
    InvalidBinaryRepresentationError,
    InvalidDatetimeFormatError,
    DatetimeFieldOverflowError,
)
_CASTS = (
    InvalidTextRepresentationError,
    InvalidBinaryRepresentationError,
    InvalidDatetimeFormatError,
    DatetimeFieldOverflowError,
)
_METHODS_WITH_A_BODY = frozenset({"POST", "PUT", "PATCH", "DELETE"})
# Nothing but ingest takes more, and it doesn't come through here: nginx allows it this much.
MAX_BODY_BYTES = 1024 * 1024  # what nginx lets through to /api/ too. Each request holds its body until this check is done, with no credentials asked
# A name, an email and a password, many times over: each is held while it waits for its password to be hashed or checked.
MAX_ACCOUNT_BODY_BYTES = 16 * 1024
_ACCOUNT_PATH_PREFIXES = ("/api/auth/", "/api/team/")
_CHECKED_ON_THE_LOOP_BYTES = 64 * 1024  # a longer body is read escape by escape on a thread, so it can't hold every other request
_SURROGATE = re.compile("[\\ud800-\\udfff]")  # undecoded bytes can hold one: json reads them with surrogatepass
_MAYBE_SURROGATE_ESCAPE = re.compile(r"\\u[dD]")
_JSON_ESCAPE = re.compile(r"\\(u[0-9a-fA-F]{4}|.)", re.DOTALL)  # left to right, so an escaped backslash can't start one
_HIGH, _LOW = range(0xD800, 0xDC00), range(0xDC00, 0xE000)
_MAX_BIGINT = 2**63 - 1  # the widest integer Postgres stores or an interval's arguments can take


def invalid_input() -> JSONResponse:
    return JSONResponse(status_code=422, content={
        "data": None,
        "error": {"code": "invalid_input", "message": INVALID_INPUT_MESSAGE},
        "detail": INVALID_INPUT_MESSAGE,
    })


def _route_template(request: Request) -> str:
    """The route as it was declared (``/api/services/{name}``): a path can hold the value that was refused.

    Worked out from the path, since a route's own ``path`` is relative when its router is included lazily.
    """
    if "route" not in request.scope:
        return "no route"
    template = request.scope["path"]
    for name, value in request.path_params.items():
        template = template.replace(str(value), f"{{{name}}}", 1) if str(value) else template
    return template


async def _odd_value(request: Request, exc: Exception) -> JSONResponse:
    if request.url.path.startswith(INGEST_PATH_PREFIXES):
        raise exc  # as it was: an exporter retries a 5xx
    logger.log(
        logging.ERROR if isinstance(exc, _CASTS) else logging.WARNING,
        "Refused a value Postgres can't hold or read: %s on %s %s", type(exc).__name__, request.method, _route_template(request),
    )
    return invalid_input()


async def _argument_not_encoded(request: Request, exc: Exception) -> JSONResponse:
    """Text that can't be encoded is the caller's. An argument of the wrong type is this side's bug."""
    if isinstance(exc.__cause__, UnicodeError):
        return await _odd_value(request, exc)
    raise exc


def _is_odd(value: object) -> bool:
    if isinstance(value, str):
        return "\x00" in value or _SURROGATE.search(value) is not None
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return not -_MAX_BIGINT - 1 <= value <= _MAX_BIGINT
    return isinstance(value, float) and not math.isfinite(value)


def holds_odd_value(arguments: object) -> bool:
    """Whether parsed JSON holds what can't be stored or read: a NUL or half a surrogate pair in text, in
    a key too, a number wider than Postgres's widest integer, or one that isn't finite.

    Walks with a stack: JSON nesting deep enough to pass the parser mustn't overflow this.
    """
    stack = [arguments]
    while stack:
        value = stack.pop()
        if isinstance(value, dict):
            stack.extend(value.keys())
            stack.extend(value.values())
        elif isinstance(value, list):
            stack.extend(value)
        elif _is_odd(value):
            return True
    return False


def holds_half_surrogate(body: bytes) -> bool:
    """Whether a JSON body decodes to text holding half a surrogate pair, which can't be written out again.

    Reads the text as ``json.loads`` would, and looks only at its escapes: a whole pair is a
    character, and ``\\\\ud800`` is a backslash and some letters. A body that can't be decoded
    isn't this check's to answer.
    """
    try:
        text = body.decode(json.detect_encoding(body), "surrogatepass")
    except (UnicodeError, LookupError):
        return False
    if _SURROGATE.search(text):
        return True
    if not _MAYBE_SURROGATE_ESCAPE.search(text):
        return False
    low_must_start_at: int | None = None
    for escape in _JSON_ESCAPE.finditer(text):
        code = int(escape[1][1:], 16) if len(escape[1]) == 5 else -1  # an int: ``None in range`` walks the whole range
        if low_must_start_at is not None:
            if code not in _LOW or escape.start() != low_must_start_at:
                return True
            low_must_start_at = None
        elif code in _HIGH:
            low_must_start_at = escape.end()
        elif code in _LOW:
            return True
    return low_must_start_at is not None


def _reads_as_json(scope: Scope) -> bool:
    """As FastAPI decides whether to parse a body: no content type, or application/json or application/*+json."""
    content_type = next((value for name, value in scope["headers"] if name == b"content-type"), None)
    if content_type is None:
        return True
    media_type = content_type.split(b";")[0].strip().lower()
    return media_type.startswith(b"application/") and (media_type.endswith(b"/json") or media_type.endswith(b"+json"))


def _most_bytes(scope: Scope) -> int:
    return MAX_ACCOUNT_BODY_BYTES if scope["path"].startswith(_ACCOUNT_PATH_PREFIXES) else MAX_BODY_BYTES


def _declares_too_much(scope: Scope) -> bool:
    length = next((value for name, value in scope["headers"] if name == b"content-length"), b"")
    return length.isdigit() and int(length) > _most_bytes(scope)


async def _whole_body(receive: Receive, most: int) -> list[Message] | None:
    """The body as it came, or None once it is over the limit: the rest isn't read."""
    messages: list[Message] = []
    size = 0
    while True:
        message = await receive()
        messages.append(message)
        size += len(message.get("body", b""))
        if size > most:
            return None
        if message["type"] != "http.request" or not message.get("more_body"):
            return messages


def _too_large() -> JSONResponse:
    message = "This request's body is too large"
    return JSONResponse(status_code=413, content={"data": None, "error": {"code": "too_large", "message": message}, "detail": message})


class RefuseOddRequest:
    """What can't be held never reaches a route: a NUL in the path or query, or half a surrogate pair in a JSON body.

    The body has to be read here. A route that keeps the value would break whatever reads
    it back, for that tenant or for everyone, so a route's own 500 is too late.
    """

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"].startswith(INGEST_PATH_PREFIXES):
            await self._app(scope, receive, send)
            return
        if "\x00" in scope["path"]:
            response = JSONResponse(status_code=404, content={"data": None, "error": "Not found", "detail": "Not found"})
            await response(scope, receive, send)
            return
        if any(nul in scope["query_string"] for nul in _NUL_IN_QUERY):
            await invalid_input()(scope, receive, send)
            return
        if scope["method"] not in _METHODS_WITH_A_BODY or not _reads_as_json(scope):
            await self._app(scope, receive, send)
            return
        if _declares_too_much(scope):
            await _too_large()(scope, receive, send)
            return
        messages = await _whole_body(receive, _most_bytes(scope))
        if messages is None:
            await _too_large()(scope, receive, send)
            return
        body = b"".join(message.get("body", b"") for message in messages)
        if len(body) > _CHECKED_ON_THE_LOOP_BYTES:
            half_surrogate = await asyncio.to_thread(holds_half_surrogate, body)
        else:
            half_surrogate = holds_half_surrogate(body)
        if half_surrogate:
            await invalid_input()(scope, receive, send)
            return
        replay = iter(messages)

        async def replayed() -> Message:
            return next(replay, None) or await receive()

        await self._app(scope, replayed, send)


def register_odd_input_handlers(app: FastAPI) -> None:
    for error in _ENCODING_AND_FORMAT_ERRORS:
        app.add_exception_handler(error, _odd_value)
    # Every other data error ends up here too, and is raised again as the 500 it is.
    app.add_exception_handler(DataError, _argument_not_encoded)
    app.add_exception_handler(InvalidArgumentError, _argument_not_encoded)
