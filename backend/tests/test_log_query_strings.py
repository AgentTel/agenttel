"""uvicorn's lines for a request or a socket leave out the query string: a socket's ticket, a link's parameters.

    "WebSocket /ws/events?ticket=…" [accepted] ──▶ "WebSocket /ws/events" [accepted]
    "GET /api/x?y=… HTTP/1.1" 200 ──────────────▶ "GET /api/x HTTP/1.1" 200
    < GET /ws/events?ticket=… HTTP/1.1 ─────────▶ < GET /ws/events HTTP/1.1   (websockets, at debug)
    any other record ───────────────────────────▶ as it was
"""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import logging
import socket
from pathlib import Path
from urllib.parse import unquote

import httpx
import pytest
import uvicorn
from uvicorn.config import HTTP_PROTOCOLS, WS_PROTOCOLS
from uvicorn.importer import import_from_string
from uvicorn.logging import AccessFormatter, DefaultFormatter
from uvicorn.protocols.utils import get_client_addr, get_path_with_query_string
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from agenttel_server.platform.logging import (
    _PATH_ARG,
    QUERY_STRING_LOGGERS,
    DropQueryStrings,
    JSONFormatter,
    setup_logging,
)

SECRET = "ticket=CANARYTICKET&x=1"


def _scope(kind: str, raw_path: bytes, **more: object) -> dict[str, object]:
    """A scope as uvicorn's protocols make one: raw_path is the path as the client sent it, cut at the
    "?", and path is raw_path percent-decoded. uvicorn 0.55 logs raw_path; before, quote(path)."""
    return {
        "type": kind, "path": unquote(raw_path.decode("ascii")), "raw_path": raw_path,
        "query_string": SECRET.encode(), "client": ("10.0.0.7", 51234), **more,
    }


SCOPE = _scope("websocket", b"/ws/events")


def _record(name: str, msg: str, *args: object) -> logging.LogRecord:
    return logging.LogRecord(name, logging.INFO, __file__, 1, msg, args, None)


def _filtered(record: logging.LogRecord) -> logging.LogRecord:
    assert DropQueryStrings().filter(record) is True
    return record


# --- each line uvicorn writes, as it writes it ---------------------------------------------------


@pytest.mark.parametrize(("msg", "extra"), [
    ('%s - "WebSocket %s" [accepted]', ()),
    ('%s - "WebSocket %s" 403', ()),
    ('%s - "WebSocket %s" %d', (500,)),
])
def test_a_socket_line_keeps_its_path_and_loses_its_query(msg, extra):
    record = _filtered(_record("uvicorn.error", msg, get_client_addr(SCOPE), get_path_with_query_string(SCOPE), *extra))

    line = DefaultFormatter("%(message)s").format(record)
    assert "/ws/events" in line
    assert "CANARYTICKET" not in line and "?" not in line
    assert "CANARYTICKET" not in JSONFormatter().format(record)
    assert "10.0.0.7:51234" in line


def test_an_access_line_keeps_its_path_and_loses_its_query():
    scope = _scope("http", b"/api/slos", method="GET", http_version="1.1")
    record = _filtered(_record(
        "uvicorn.access", '%s - "%s %s HTTP/%s" %d',
        get_client_addr(scope), scope["method"], get_path_with_query_string(scope), scope["http_version"], 200,
    ))

    line = AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s', use_colors=False).format(record)
    assert line == '10.0.0.7:51234 - "GET /api/slos HTTP/1.1" 200 OK'


@pytest.mark.parametrize(("msg", "args"), [
    ("< GET %s HTTP/1.1", (get_path_with_query_string(SCOPE),)),  # websockets.legacy, and websockets < 17
    ("< %s %s %s", ("GET", get_path_with_query_string(SCOPE), "HTTP/1.1")),  # websockets >= 17
])
def test_the_websockets_librarys_handshake_line_loses_its_query(msg, args):
    """uvicorn hands its uvicorn.error logger to websockets, which logs the request line at debug, before the app runs."""
    record = _filtered(logging.LogRecord("uvicorn.error", logging.DEBUG, __file__, 1, msg, args, None))

    assert record.getMessage() == "< GET /ws/events HTTP/1.1"
    assert "CANARYTICKET" not in JSONFormatter().format(record)


@pytest.mark.parametrize("raw_path", [b"/one%2Ftwo", b"/%41", b"/a%3Fb", b"/caf%C3%A9", b'/a"b'])
def test_only_the_query_goes_whichever_way_uvicorn_writes_the_path(raw_path):
    """An escaped "?" (%3F) is part of the path: the line keeps it, as uvicorn wrote it, and loses the query."""
    scope = _scope("websocket", raw_path)
    record = _filtered(_record(
        "uvicorn.error", '%s - "WebSocket %s" [accepted]', get_client_addr(scope), get_path_with_query_string(scope),
    ))

    assert record.args[1] == get_path_with_query_string({**scope, "query_string": b""})
    assert "CANARYTICKET" not in record.getMessage()


def test_a_path_without_a_query_is_left_as_it_is():
    record = _filtered(_record("uvicorn.error", '%s - "WebSocket %s" [accepted]', "1.2.3.4:5", "/ws/events"))
    assert record.getMessage() == '1.2.3.4:5 - "WebSocket /ws/events" [accepted]'


@pytest.mark.parametrize(("msg", "args"), [
    ("ASGI callable should return None, but returned '%s'.", ("/x?y=1",)),
    ("Invalid HTTP request received.", ()),
    ('%s - "WebSocket %s" [accepted]', ({"not": "a tuple"},)),  # logging keeps a lone mapping as the args
    ('%s - "WebSocket %s" [accepted]', ("too few",)),
    ('%s - "WebSocket %s" [accepted]', ("1.2.3.4:5", 42)),
])
def test_any_other_record_goes_through_as_it_was(msg, args):
    record = logging.LogRecord("uvicorn.error", logging.INFO, __file__, 1, msg, args, None)
    before = record.args

    assert DropQueryStrings().filter(record) is True
    assert record.args == before


# --- the installed uvicorn has no line this misses ----------------------------------------------


def _log_calls(sources: list[Path], logs_a_path) -> list[tuple[str, str, int]]:
    """(file, format, index of the path among its args) for each log call in these files that logs a path."""
    found = []
    for source in sources:
        for node in ast.walk(ast.parse(source.read_text())):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            if node.func.attr not in {"debug", "info", "warning", "error", "log"}:
                continue
            args = node.args[1:] if node.func.attr == "log" else node.args
            if not args or not isinstance(args[0], ast.Constant) or not isinstance(args[0].value, str):
                continue
            for i, arg in enumerate(args[1:]):
                if logs_a_path(arg):
                    found.append((f"{source.parent.name}/{source.name}", args[0].value, i))
    return found


def _package(name: str) -> Path:
    return Path(importlib.util.find_spec(name).origin).parent


def test_every_line_uvicorn_logs_a_path_on_is_one_the_filter_knows():
    root = _package("uvicorn") / "protocols"
    lines = _log_calls(
        sorted([*root.glob("http/*.py"), *root.glob("websockets/*.py")]),
        lambda arg: isinstance(arg, ast.Call) and getattr(arg.func, "id", None) == "get_path_with_query_string",
    )
    files = {file.split("/")[1] for file, _, _ in lines}

    assert {"h11_impl.py", "httptools_impl.py", "websockets_impl.py"} <= files  # the scan read the protocols
    assert [(f, fmt, i) for f, fmt, i in lines if _PATH_ARG.get(fmt) != i] == []


def test_every_line_the_websockets_library_logs_a_request_path_on_is_one_the_filter_knows():
    """Its server logs on the logger uvicorn gives it, uvicorn.error: the request line, at debug."""
    root = _package("websockets")
    sources = [path for path in (root / "server.py", root / "legacy" / "server.py") if path.exists()]
    lines = _log_calls(
        sources,
        lambda arg: (isinstance(arg, ast.Name) and arg.id == "path") or (isinstance(arg, ast.Attribute) and arg.attr == "path"),
    )

    assert lines  # the scan found the request line
    assert [(f, fmt, i) for f, fmt, i in lines if _PATH_ARG.get(fmt) != i] == []


# --- through real uvicorn ------------------------------------------------------------------------


class _Served(uvicorn.Server):
    def __init__(self, config: uvicorn.Config) -> None:
        super().__init__(config)
        self.listening = asyncio.Event()

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets)
        self.listening.set()

    def install_signal_handlers(self) -> None:
        pass


async def _app(scope, receive, send):
    if scope["type"] == "lifespan":
        return
    if scope["type"] == "http":
        await receive()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})
        return
    await receive()  # websocket.connect
    if scope["path"] == "/refused":
        await send({"type": "websocket.close", "code": 4001})
        return
    await send({"type": "websocket.accept"})
    await send({"type": "websocket.close", "code": 1000})


def _installed(protocols: dict[str, str | None]) -> list[str]:
    """The implementations this uvicorn names and can load (wsproto, say, only when it is installed)."""
    names = []
    for name, path in protocols.items():
        if name in ("auto", "none") or path is None:
            continue
        try:
            import_from_string(path)
        except Exception:  # noqa: BLE001 - its package isn't installed
            continue
        names.append(name)
    return names


WS_IMPLEMENTATIONS = _installed(WS_PROTOCOLS)
HTTP_IMPLEMENTATIONS = _installed(HTTP_PROTOCOLS)


def test_the_real_server_cases_run_on_what_uvicorn_standard_installs():
    """An empty list would skip every case below without a word."""
    assert {"h11", "httptools"} <= set(HTTP_IMPLEMENTATIONS)
    assert "websockets" in WS_IMPLEMENTATIONS or "websockets-sansio" in WS_IMPLEMENTATIONS


@pytest.fixture
def uvicorn_lines():
    """What uvicorn's two loggers print, with the app's filter on them as setup_logging puts it there."""
    lines: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append(record.getMessage())

    loggers = [logging.getLogger(name) for name in (*QUERY_STRING_LOGGERS, "uvicorn.asgi")]
    kept = [(lg.level, lg.filters[:], lg.handlers[:], lg.propagate) for lg in loggers]
    for lg in loggers[:len(QUERY_STRING_LOGGERS)]:
        lg.filters[:] = [f for f in lg.filters if not isinstance(f, DropQueryStrings)]
        lg.addFilter(DropQueryStrings())
        lg.addHandler(Capture())
    yield lines
    for lg, (level, filters, handlers, propagate) in zip(loggers, kept):
        lg.setLevel(level)
        lg.filters[:] = filters
        lg.handlers[:] = handlers
        lg.propagate = propagate


@pytest.mark.parametrize("level", ["info", "debug"])
@pytest.mark.parametrize("http", HTTP_IMPLEMENTATIONS)
@pytest.mark.parametrize("ws", WS_IMPLEMENTATIONS)
async def test_real_uvicorn_logs_no_query_string(uvicorn_lines, ws, http, level):
    server = _Served(uvicorn.Config(
        _app, host="127.0.0.1", port=0, loop="asyncio", ws=ws, http=http, lifespan="off",
        log_config=None, log_level=level, access_log=True,
    ))
    task = asyncio.create_task(server.serve())
    try:
        await asyncio.wait_for(server.listening.wait(), 5)
        port = server.servers[0].sockets[0].getsockname()[1]
        async with connect(f"ws://127.0.0.1:{port}/accepted?{SECRET}") as client:
            await client.wait_closed()
        with pytest.raises(InvalidStatus):
            async with connect(f"ws://127.0.0.1:{port}/refused?{SECRET}"):
                pass
        async with httpx.AsyncClient() as client:
            assert (await client.get(f"http://127.0.0.1:{port}/plain?{SECRET}")).status_code == 200
            assert (await client.get(f"http://127.0.0.1:{port}/a%2Fb%3Fc?{SECRET}")).status_code == 200
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 5)

    printed = "\n".join(uvicorn_lines)
    assert '"WebSocket /accepted" [accepted]' in printed
    assert '"WebSocket /refused" 403' in printed
    assert '"GET /plain HTTP/1.1" 200' in printed
    escaped = get_path_with_query_string(_scope("http", b"/a%2Fb%3Fc", query_string=b""))
    assert f'"GET {escaped} HTTP/1.1" 200' in printed  # uvicorn 0.55 writes "/a%2Fb%3Fc", as sent
    if level == "debug" and ws.startswith("websockets"):
        assert "< GET /accepted HTTP/1.1" in printed  # the websockets library's own line, logged and cut
    assert "CANARYTICKET" not in printed


# --- set up with the app's logging ---------------------------------------------------------------


def test_setup_logging_puts_the_filter_on_both_loggers_once():
    root = logging.getLogger()
    kept = (root.level, root.handlers[:], {n: (logging.getLogger(n).level, logging.getLogger(n).filters[:]) for n in QUERY_STRING_LOGGERS})
    try:
        setup_logging("INFO")
        setup_logging("INFO")
        for name in QUERY_STRING_LOGGERS:
            assert sum(isinstance(f, DropQueryStrings) for f in logging.getLogger(name).filters) == 1
    finally:
        root.setLevel(kept[0])
        root.handlers[:] = kept[1]
        for name, (level, filters) in kept[2].items():
            logging.getLogger(name).setLevel(level)
            logging.getLogger(name).filters[:] = filters
