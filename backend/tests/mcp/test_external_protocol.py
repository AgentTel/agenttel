"""What the connector says to an external MCP server, and what it takes from the answer.

    registering ──▶ initialize ──▶ notifications/initialized ──▶ tools/list
                    a JSON-RPC or HTTP error, an unreadable answer or a dropped connection on it: a plain
                    server, so tools/list decides. A refused login stops there
    an ended session ▶ a 404, or a 400 to a tool call whose ping is refused with a 400 or 404: reopened once and sent
                    again, one reopen at a time; one that fails or hangs keeps the old session and says so. tools/list on any 400
    any other 400 ──▶ a failed call, run once, with the session and the listing left as they were. A body's words decide nothing
    every request ──▶ Accept: application/json, text/event-stream; the session and version once there are any
    an answer ─────▶ JSON or SSE, up to a fixed size and time; beyond either it is a failed answer
    a tool ────────▶ one that can't be built is skipped; a short description gets the fallback text
    isError ───────▶ the tool failed, in a fixed sentence

Nothing here connects anywhere: every request ends at a mock transport.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from agenttel_server.agents.capabilities import capability_registry
from agenttel_server.auth.errors import register_auth_error_handlers
from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import Role, UserCreate
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.main import include_mcp_routes
from agenttel_server.mcp import external_agent
from agenttel_server.mcp.external_agent import (
    COULDNT_REACH,
    SERVER_ANSWERED_ERROR,
    external_agent_connector,
)
from agenttel_server.mcp.models import ExternalMcpServer, ExternalMcpServerStatus
from agenttel_server.mcp.startup import reconnect_external_mcp_servers
from agenttel_server.models.capabilities import ToolCallContext

PUBLIC = "93.184.216.34"
URL = "http://mcp.example.com/mcp"
TOOL = {"name": "lookup", "description": "Looks something up", "inputSchema": {"type": "object", "properties": {}}}
ACCEPT = {"application/json", "text/event-stream"}
NOT_INITIALIZED = "Bad Request: Server not initialized"


def _refusal(message: str, status: int = 400) -> httpx.Response:
    """An error as the MCP SDK's transport writes one."""
    return httpx.Response(status, json={"jsonrpc": "2.0", "error": {"code": -32000, "message": message}, "id": None})


class Far:
    """A server as the MCP spec's Streamable HTTP describes one, unless a test says otherwise.

    Refuses a request that doesn't accept both answer types, and anything but ``initialize``
    without a session.
    """

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.tools: list = [TOOL]
        self.sessions = 0
        self.expired: set[str] = set()
        self.sse = False
        self.tool_answer: dict = {"content": [{"type": "text", "text": "\"ok\""}]}
        self.on_initialize: httpx.Response | Exception | None = None
        self.stream_for: dict[str, httpx.Response] = {}
        self.ended_session_answer = 404
        self.sessionless_initializes = 0

    def methods(self) -> list[str]:
        return [json.loads(r.content)["method"] for r in self.requests]

    def _answer(self, message: dict, result: dict, headers: dict | None = None) -> httpx.Response:
        body = {"jsonrpc": "2.0", "id": message["id"], "result": result}
        if not self.sse:
            return httpx.Response(200, json=body, headers=headers)
        # What a server may send first: a notification of its own, and a request of its own, on the same stream.
        notice = json.dumps({"jsonrpc": "2.0", "method": "notifications/progress", "params": {"progress": 1}})
        text = f"event: message\ndata: {notice}\n\n: a comment\nevent: message\ndata: {json.dumps(body)}\n\n"
        return httpx.Response(200, content=text.encode(), headers={"Content-Type": "text/event-stream", **(headers or {})})

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        message = json.loads(request.content)
        method = message["method"]
        if {part.strip() for part in request.headers.get("accept", "").split(",")} < ACCEPT:
            return httpx.Response(406)
        if method in self.stream_for:
            return self.stream_for[method]
        if method == "initialize":
            if isinstance(self.on_initialize, Exception):
                raise self.on_initialize
            if self.on_initialize is not None:
                return self.on_initialize
            self.sessions += 1
            gives_none = self.sessionless_initializes > 0
            self.sessionless_initializes -= gives_none
            return self._answer(
                message,
                {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}}, "serverInfo": {"name": "far", "version": "1"}},
                None if gives_none else {"Mcp-Session-Id": f"session-{self.sessions}"},
            )
        session = request.headers.get("mcp-session-id")
        if session is None:
            return _refusal("Bad Request: Mcp-Session-Id header is required")
        if request.headers.get("mcp-protocol-version") != "2025-03-26":
            return httpx.Response(400)
        if session in self.expired:
            return _refusal(NOT_INITIALIZED) if self.ended_session_answer == 400 else httpx.Response(self.ended_session_answer)
        if method == "notifications/initialized":
            assert "id" not in message
            return httpx.Response(202)
        if method == "ping":
            return self._answer(message, {})
        if method == "tools/list":
            return self._answer(message, {"tools": self.tools})
        return self._answer(message, self.tool_answer)


class PlainFar:
    """A server that only knows tools/list and tools/call, as the platform's own did."""

    def __init__(self, unknown_method_status: int = 200, on_initialize: httpx.Response | Exception | None = None) -> None:
        self.methods: list[str] = []
        self.unknown_method_status = unknown_method_status
        self.on_initialize = on_initialize

    def handle(self, request: httpx.Request) -> httpx.Response:
        message = json.loads(request.content)
        self.methods.append(message["method"])
        if message["method"] == "initialize" and isinstance(self.on_initialize, Exception):
            raise self.on_initialize
        if message["method"] == "initialize" and self.on_initialize is not None:
            return self.on_initialize
        if message["method"] == "tools/list":
            result = {"tools": [TOOL]}
        elif message["method"] == "tools/call":
            result = {"content": [{"type": "text", "text": "\"ok\""}]}
        else:
            return httpx.Response(
                self.unknown_method_status,
                json={"jsonrpc": "2.0", "id": message.get("id"), "error": {"code": -32601, "message": "Method not found"}},
            )
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": result})


def _route_to(monkeypatch, handler) -> None:
    """The connector's real client and PinnedTransport, with the socket swapped for ``handler``."""
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda *a, **k: httpx.MockTransport(handler))
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(**{"transport": httpx.MockTransport(handler), **kw}))


@pytest.fixture(autouse=True)
def forget_servers():
    yield
    for known in list(external_agent_connector._servers.values()):
        capability_registry.unregister_tools(f"external:{known.name}", tenant_id=known.tenant_id)
    external_agent_connector._servers.clear()


@pytest.fixture
def far(monkeypatch, answers):
    answers["mcp.example.com"] = [PUBLIC]
    server = Far()
    _route_to(monkeypatch, server.handle)
    return server


@pytest.fixture
async def mcp_client(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    await auth_storage.initialize(storage.db)
    app = FastAPI()
    register_auth_error_handlers(app)
    include_mcp_routes(app)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


def _tenant() -> str:
    return f"t-{uuid.uuid4().hex[:8]}"


async def _bearer(role: Role, tenant: str) -> dict[str, str]:
    name = f"u{uuid.uuid4().hex[:10]}"
    user = await auth_storage.create_user(UserCreate(
        username=name, password="a-test-password-1", email=f"{name}@test.local", role=role, tenant_id=tenant,
    ))
    token = JWTManager(settings.jwt_secret_key).create_access_token(user.id, name, role.value, tenant)
    return {"Authorization": f"Bearer {token}"}


def _server(tenant: str, url: str = URL, **fields) -> ExternalMcpServer:
    return ExternalMcpServer(name="s", url=url, tenant_id=tenant, **fields)


async def _call(tenant: str, tool: str = "lookup"):
    return await capability_registry.call_tool(
        "external:s", tool, {}, ToolCallContext(tenant_id=tenant, caller_agent_id="test"),
    )


# --- the handshake ---------------------------------------------------------------------------


async def test_a_session_is_opened_before_anything_else(far):
    tenant = _tenant()

    tools = await external_agent_connector.connect(_server(tenant))

    assert [t.name for t in tools] == ["lookup"]
    assert far.methods() == ["initialize", "notifications/initialized", "tools/list"]
    start = json.loads(far.requests[0].content)
    assert start["params"]["protocolVersion"]
    assert start["params"]["clientInfo"]["name"] == "agenttel"
    assert "capabilities" in start["params"]
    assert "id" not in json.loads(far.requests[1].content)


async def test_every_request_accepts_both_answers_and_names_its_session(far):
    tenant = _tenant()
    await external_agent_connector.connect(_server(tenant))

    result = await _call(tenant)

    assert result.success is True, result.error
    for request in far.requests:
        assert {part.strip() for part in request.headers["accept"].split(",")} == ACCEPT
    for request in far.requests[1:]:
        assert request.headers["mcp-session-id"] == "session-1"
        assert request.headers["mcp-protocol-version"] == "2025-03-26"


async def test_each_request_has_its_own_id(far):
    tenant = _tenant()
    await external_agent_connector.connect(_server(tenant))
    await _call(tenant)
    await _call(tenant)

    ids = [json.loads(r.content)["id"] for r in far.requests if "id" in json.loads(r.content)]
    assert len(ids) == len(set(ids))


async def test_an_answer_can_come_as_a_stream_of_events(far):
    far.sse = True
    tenant = _tenant()

    tools = await external_agent_connector.connect(_server(tenant))
    result = await _call(tenant)

    assert [t.name for t in tools] == ["lookup"]
    assert result.success is True, result.error
    assert result.data == "ok"


async def test_an_event_stream_that_ends_without_the_answer_is_a_failed_answer(far):
    tenant = _tenant()
    await external_agent_connector.connect(_server(tenant))
    far.stream_for["tools/call"] = httpx.Response(
        200, content=b"data: {\"jsonrpc\":\"2.0\",\"method\":\"notifications/x\"}\n\n",
        headers={"Content-Type": "text/event-stream"},
    )

    result = await _call(tenant)

    assert result.success is False
    assert result.error.message == SERVER_ANSWERED_ERROR


async def test_a_tool_call_on_an_expired_session_opens_a_new_one_and_tries_once_more(far):
    tenant = _tenant()
    await external_agent_connector.connect(_server(tenant))
    far.expired.add("session-1")

    result = await _call(tenant)

    assert result.success is True, result.error
    assert far.sessions == 2
    assert far.requests[-1].headers["mcp-session-id"] == "session-2"


async def test_a_session_that_stays_expired_is_a_failure_not_a_loop(far):
    tenant = _tenant()
    await external_agent_connector.connect(_server(tenant))
    far.expired.update({"session-1", "session-2"})

    result = await _call(tenant)

    assert result.success is False
    assert result.error.message == SERVER_ANSWERED_ERROR
    assert far.sessions == 2


async def _connected(tenant: str) -> ExternalMcpServer:
    server = _server(tenant)
    await external_agent_connector.connect(server)
    return server


@pytest.mark.parametrize("failure", [
    httpx.Response(503),
    httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "busy"}}),
    httpx.Response(200, text="not json"),
    httpx.RemoteProtocolError("dropped"),
    httpx.ConnectError("down"),
], ids=["http-error", "json-rpc-error", "unreadable", "dropped", "down"])
async def test_a_reopen_that_fails_costs_that_call_and_says_so_and_the_next_one_works(far, failure):
    """The strict server this is about refuses anything without a session, so losing the old one lost every later call."""
    tenant = _tenant()
    server = await _connected(tenant)
    far.expired.add("session-1")
    far.on_initialize = failure

    failed = await _call(tenant)

    assert failed.success is False
    assert server.session_id == "session-1"
    assert server.status == ExternalMcpServerStatus.ERROR
    assert server.last_error

    far.on_initialize = None
    worked = await _call(tenant)

    assert worked.success is True, worked.error
    assert server.session_id == "session-2"
    assert server.status == ExternalMcpServerStatus.CONNECTED
    assert server.last_error is None


async def test_a_reopen_cut_off_by_the_tools_time_limit_isnt_a_failed_reopen(far, monkeypatch):
    """The tool's own limit, set when it was built, can cancel a reopen before the request's limit raises anything.
    That limit is the caller's, so the listing and the failure the others would share stay as they were."""
    monkeypatch.setattr(settings, "mcp_external_timeout_seconds", 0.3)
    tenant = _tenant()
    server = await _connected(tenant)
    monkeypatch.setattr(settings, "mcp_external_timeout_seconds", 30)
    far.expired.add("session-1")
    never = asyncio.Event()

    async def initialize_hangs(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["method"] == "initialize":
            await never.wait()
        return far.handle(request)

    _route_to(monkeypatch, initialize_hangs)

    assert (await _call(tenant)).success is False
    assert server.status == ExternalMcpServerStatus.CONNECTED
    assert server.last_error is None
    assert server._failed_reopen is None
    assert server.session_id == "session-1"


async def test_a_failed_rediscovery_keeps_a_session_that_still_works(far):
    tenant = _tenant()
    server = await _connected(tenant)
    far.on_initialize = httpx.Response(503)

    await external_agent_connector.rediscover("s", tenant)

    assert server.session_id == "session-1"
    assert (await _call(tenant)).success is True


async def test_a_failed_rediscovery_of_an_ended_session_recovers_on_the_next_call(far):
    tenant = _tenant()
    server = await _connected(tenant)
    far.expired.add("session-1")
    far.on_initialize = httpx.Response(503)

    with pytest.raises(httpx.HTTPStatusError):
        await external_agent_connector.rediscover("s", tenant)

    assert server.status == ExternalMcpServerStatus.ERROR
    far.on_initialize = None
    assert (await _call(tenant)).success is True
    assert server.session_id == "session-2"
    assert server.status == ExternalMcpServerStatus.ERROR  # until a rediscovery works
    await external_agent_connector.rediscover("s", tenant)
    assert server.status == ExternalMcpServerStatus.CONNECTED


async def test_a_server_that_gave_a_session_and_answers_400_without_one_gets_a_new_one(far):
    """A reopen's initialize gave none this once, and the server wants one again: it still counts as one that gave a session."""
    tenant = _tenant()
    server = await _connected(tenant)
    far.expired.add("session-1")
    far.sessionless_initializes = 1

    assert (await _call(tenant)).success is False
    assert server.session_id is None

    later = await _call(tenant)

    assert later.success is True, later.error
    assert server.session_id == "session-3"
    assert far.requests[-1].headers["mcp-session-id"] == "session-3"


async def test_a_400_from_a_server_that_never_gave_a_session_is_just_a_failure(monkeypatch, answers):
    answers["mcp.example.com"] = [PUBLIC]
    plain = PlainFar()
    _route_to(monkeypatch, plain.handle)
    tenant = _tenant()
    await _connected(tenant)
    plain.methods.clear()

    def refuse_calls(request: httpx.Request) -> httpx.Response:
        plain.methods.append(json.loads(request.content)["method"])
        return httpx.Response(400)

    _route_to(monkeypatch, refuse_calls)

    assert (await _call(tenant)).error.message == SERVER_ANSWERED_ERROR
    assert plain.methods == ["tools/call"]


async def test_a_server_that_answers_400_to_a_session_it_forgot_gets_a_new_one(far):
    """As a transport the MCP SDK has just built does, and as the SDK's examples answer an id they don't know."""
    tenant = _tenant()
    server = await _connected(tenant)
    far.expired.add("session-1")
    far.ended_session_answer = 400

    result = await _call(tenant)

    assert result.success is True, result.error
    assert server.session_id == "session-2"
    assert far.methods().count("tools/call") == 2


async def test_a_session_that_stays_refused_is_one_reopen_and_one_resend_not_a_loop(far):
    tenant = _tenant()
    server = await _connected(tenant)
    far.stream_for["tools/call"] = _refusal(NOT_INITIALIZED)
    far.stream_for["ping"] = httpx.Response(400)

    assert (await _call(tenant)).error.message == SERVER_ANSWERED_ERROR
    assert far.sessions == 2
    assert far.methods().count("tools/call") == 2
    assert far.methods().count("ping") == 1
    assert server.status == ExternalMcpServerStatus.CONNECTED


SAYS_THE_SESSION = [
    lambda: _refusal(NOT_INITIALIZED),
    lambda: _refusal("Bad Request: Mcp-Session-Id header is required"),
    lambda: _refusal("Bad Request: No valid session ID provided"),
    lambda: _refusal("Session not found"),
    lambda: _refusal("Session not found: 3f1c9e"),
    lambda: httpx.Response(400, json={"error": {"message": "payment declined"}, "detail": "missing session"}),
    lambda: httpx.Response(400, json={"detail": "Session not found"}),
    lambda: httpx.Response(400, json={"error": "invalid_session"}),
    lambda: httpx.Response(400, text="Unknown session"),
    lambda: httpx.Response(400, text="Invalid session"),
]
SAYS_THE_SESSION_IDS = [
    "sdk-not-initialized", "sdk-header-required", "sdk-example", "not-found", "with-an-id", "a-stray-detail",
    "in-detail", "a-code", "plain-text", "plain-text-invalid",
]
SAYS_SOMETHING_ELSE = [
    lambda: httpx.Response(400),
    lambda: httpx.Response(400, json={"error": "v must be a number"}),
    lambda: _refusal("Session expired, and also this is someone's own wording"),
    lambda: httpx.Response(400, text="Bad Request"),
]


@pytest.mark.parametrize("answer", SAYS_THE_SESSION, ids=SAYS_THE_SESSION_IDS)
async def test_a_400_that_names_the_session_with_a_ping_answered_is_that_calls_own(far, answer):
    """The tool may have run. The words of a 400 are the server's or a tool's, and the session has just answered."""
    tenant = _tenant()
    server = await _connected(tenant)
    far.stream_for["tools/call"] = answer()

    assert (await _call(tenant)).error.message == SERVER_ANSWERED_ERROR

    assert far.methods().count("tools/call") == 1
    assert far.methods().count("ping") == 1
    assert far.methods().count("initialize") == 1
    assert server.session_id == "session-1"
    assert server.status == ExternalMcpServerStatus.CONNECTED
    assert server.last_error is None


@pytest.mark.parametrize("ping_status", [400, 404])
@pytest.mark.parametrize("answer", SAYS_THE_SESSION + SAYS_SOMETHING_ELSE, ids=[*SAYS_THE_SESSION_IDS, "empty", "a-tools-words", "own-wording", "bad-request"])
async def test_any_400_with_its_ping_refused_is_one_reopen_and_one_resend(far, monkeypatch, caplog, answer, ping_status):
    """A session forgotten in any words, or none: what the ping is told decides."""
    tenant = _tenant()
    server = await _connected(tenant)
    far.requests.clear()
    refused = []

    def refuse_the_old_session(request: httpx.Request) -> httpx.Response:
        if request.headers.get("mcp-session-id") == "session-1":
            far.requests.append(request)
            method = json.loads(request.content)["method"]
            refused.append(method)
            return answer() if method == "tools/call" else httpx.Response(ping_status)
        return far.handle(request)

    _route_to(monkeypatch, refuse_the_old_session)
    with caplog.at_level(logging.WARNING):
        result = await _call(tenant)

    assert result.success is True, result.error
    assert refused == ["tools/call", "ping"]
    assert far.methods() == ["tools/call", "ping", "initialize", "notifications/initialized", "tools/call"]
    assert server.session_id == "session-2"
    assert server.status == ExternalMcpServerStatus.CONNECTED
    assert "sent again" in caplog.text


async def test_the_ping_goes_in_the_session_the_call_was_sent_in(far):
    tenant = _tenant()
    await _connected(tenant)
    far.stream_for["tools/call"] = httpx.Response(400)
    far.requests.clear()

    await _call(tenant)

    call, ping = far.requests
    assert json.loads(ping.content)["method"] == "ping"
    assert ping.headers["mcp-session-id"] == call.headers["mcp-session-id"] == "session-1"
    assert ping.headers["mcp-protocol-version"] == call.headers["mcp-protocol-version"]
    assert json.loads(ping.content)["id"] != json.loads(call.content)["id"]


@pytest.mark.parametrize("answer", [
    lambda: httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "error": {"code": -32601, "message": "Method not found"}}),
    lambda: httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}}),
    lambda: httpx.Response(202),
    lambda: httpx.Response(200, text="not json"),
    lambda: httpx.Response(200, stream=_Endless(b"{", then_hang=True), headers={"Content-Type": "text/event-stream"}),
], ids=["method-not-found", "answered", "accepted", "unreadable", "a-stalled-stream"])
async def test_a_ping_the_session_answered_in_any_way_means_it_is_alive(far, answer):
    tenant = _tenant()
    server = await _connected(tenant)
    far.stream_for["tools/call"] = httpx.Response(400)
    far.stream_for["ping"] = answer()

    assert (await _call(tenant)).error.message == SERVER_ANSWERED_ERROR

    assert far.methods().count("tools/call") == 1
    assert far.methods().count("initialize") == 1
    assert server.session_id == "session-1"
    assert server.status == ExternalMcpServerStatus.CONNECTED


@pytest.mark.parametrize("failure", [
    httpx.Response(500),
    httpx.Response(503),
    httpx.Response(401),
    httpx.Response(403),
    httpx.Response(302, headers={"Location": "http://elsewhere.example.com/"}),
    httpx.RemoteProtocolError("dropped"),
    httpx.ConnectError("down"),
    httpx.ReadTimeout("slow"),
], ids=["500", "503", "401", "403", "redirect", "dropped", "down", "read-timeout"])
async def test_a_ping_that_fails_sends_nothing_again_since_nobody_knows(far, monkeypatch, failure):
    tenant = _tenant()
    server = await _connected(tenant)

    def ping_fails(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["method"] == "ping":
            far.requests.append(request)
            if isinstance(failure, Exception):
                raise failure
            return failure
        return far.handle(request)

    _route_to(monkeypatch, ping_fails)
    far.stream_for["tools/call"] = httpx.Response(400)

    assert (await _call(tenant)).error.message == SERVER_ANSWERED_ERROR

    assert far.methods().count("tools/call") == 1
    assert far.methods().count("initialize") == 1
    assert server.session_id == "session-1"
    assert server.status == ExternalMcpServerStatus.CONNECTED
    assert server.last_error is None


async def test_a_ping_that_hangs_has_a_short_limit_and_sends_nothing_again(far, monkeypatch):
    monkeypatch.setattr(settings, "mcp_external_timeout_seconds", 2.0)
    tenant = _tenant()
    server = await _connected(tenant)
    far.stream_for["tools/call"] = httpx.Response(400)
    pinged = []

    async def ping_hangs(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["method"] == "ping":
            pinged.append(request)
            await asyncio.Event().wait()
        return far.handle(request)

    _route_to(monkeypatch, ping_hangs)
    started = asyncio.get_running_loop().time()

    result = await _call(tenant)

    assert asyncio.get_running_loop().time() - started < 1.5  # the tool's own limit would have been 2 and said it timed out
    assert result.error.message == SERVER_ANSWERED_ERROR
    assert len(pinged) == 1
    assert far.methods().count("tools/call") == 1
    assert server.session_id == "session-1"
    assert server.status == ExternalMcpServerStatus.CONNECTED


async def test_a_400_whose_body_stalls_costs_no_more_than_its_headers(far, monkeypatch):
    """Nothing reads it now. It used to take the tool's whole limit, and read as a timeout."""
    monkeypatch.setattr(settings, "mcp_external_timeout_seconds", 2.0)
    tenant = _tenant()
    await _connected(tenant)
    far.stream_for["tools/call"] = httpx.Response(400, stream=_Endless(b"{", then_hang=True))
    started = asyncio.get_running_loop().time()

    result = await _call(tenant)

    assert asyncio.get_running_loop().time() - started < 1.5
    assert result.error.message == SERVER_ANSWERED_ERROR
    assert far.methods().count("tools/call") == 1


async def test_a_404_is_still_a_session_gone_and_needs_no_ping(far):
    tenant = _tenant()
    await _connected(tenant)
    far.expired.add("session-1")

    assert (await _call(tenant)).success is True

    assert "ping" not in far.methods()


async def test_calls_on_a_session_forgotten_with_a_400_share_one_reopen(far):
    tenant = _tenant()
    server = await _connected(tenant)
    far.expired.add("session-1")
    far.ended_session_answer = 400
    far.requests.clear()

    results = await asyncio.gather(*(_call(tenant) for _ in range(4)))

    assert [r.error for r in results if not r.success] == []
    assert far.methods().count("initialize") == 1
    assert server.session_id == "session-2"
    assert server.status == ExternalMcpServerStatus.CONNECTED


async def test_a_call_sent_with_no_session_to_a_server_that_gave_one_pings_with_none(far):
    """A reopen's initialize gave none this once, so there is no session to ask about, but the server still says if it wants one."""
    tenant = _tenant()
    server = await _connected(tenant)
    far.expired.add("session-1")
    far.sessionless_initializes = 1
    await _call(tenant)
    assert server.session_id is None
    far.requests.clear()

    assert (await _call(tenant)).success is True

    assert far.methods() == ["tools/call", "ping", "initialize", "notifications/initialized", "tools/call"]
    assert "mcp-session-id" not in far.requests[1].headers


# --- a reopen that hangs ---------------------------------------------------------------------


@pytest.mark.parametrize("ended_session_answer", [404, 400])
async def test_a_hung_reopen_is_the_servers_silence_and_shows_in_the_listing(far, monkeypatch, ended_session_answer):
    """With the tool's limit and the request's the same number, the tool's cut it off first and nothing showed anywhere."""
    monkeypatch.setattr(settings, "mcp_external_timeout_seconds", 2.0)
    tenant = _tenant()
    server = await _connected(tenant)
    far.expired.add("session-1")
    far.ended_session_answer = ended_session_answer
    hung = [True]

    async def initialize_hangs(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["method"] == "initialize" and hung[0]:
            await asyncio.Event().wait()
        return far.handle(request)

    _route_to(monkeypatch, initialize_hangs)

    result = await _call(tenant)

    assert result.error.message == COULDNT_REACH
    assert server.status == ExternalMcpServerStatus.ERROR
    assert server.last_error
    assert isinstance(server._failed_reopen, asyncio.TimeoutError)
    assert server.session_id == "session-1"

    hung[0] = False
    assert (await _call(tenant)).success is True
    assert server.status == ExternalMcpServerStatus.CONNECTED
    assert server.last_error is None


async def test_calls_waiting_on_a_hung_reopen_share_the_servers_silence(far, monkeypatch):
    monkeypatch.setattr(settings, "mcp_external_timeout_seconds", 2.0)
    tenant = _tenant()
    server = await _connected(tenant)
    far.expired.add("session-1")
    initializes = []

    async def initialize_hangs(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["method"] == "initialize":
            initializes.append(request)
            await asyncio.Event().wait()
        return far.handle(request)

    _route_to(monkeypatch, initialize_hangs)

    results = await asyncio.gather(*(_call(tenant) for _ in range(5)))

    assert [r.error.message for r in results] == [COULDNT_REACH] * 5
    assert len(initializes) == 1
    assert server.status == ExternalMcpServerStatus.ERROR


@pytest.mark.parametrize("answer", [
    lambda: httpx.Response(400),
    lambda: httpx.Response(400, json={"error": "card declined after capture"}),
    lambda: _refusal("v must be a number"),
    lambda: httpx.Response(400, text="Bad Request"),
    lambda: httpx.Response(400, json={"error": "payment session expired"}),
    lambda: httpx.Response(400, json={"error": "No valid session for card 42"}),
    lambda: httpx.Response(400, json={"error": "server not initialized: the card vault"}),
    lambda: httpx.Response(400, json={"error": {"message": "fine", "data": NOT_INITIALIZED}}),
    lambda: httpx.Response(400, json={"note": NOT_INITIALIZED}),
    lambda: httpx.Response(400, json=[NOT_INITIALIZED]),
    lambda: httpx.Response(400, content=b"\xff\xfe not text"),
    lambda: httpx.Response(400, text=NOT_INITIALIZED + " " * 100_000),
    lambda: httpx.Response(400, stream=httpx.ByteStream(NOT_INITIALIZED.encode()), headers={"Content-Encoding": "gzip"}),
], ids=[
    "empty", "a-tools-words", "json-rpc-error", "bad-request", "its-own-session", "starts-the-same", "ends-differently",
    "only-in-data", "another-field", "a-list", "not-text", "too-long", "compressed",
])
async def test_a_tool_answering_a_plain_400_runs_once_and_changes_nothing(far, answer):
    """A server can run the tool and then answer 400, so a second try can run it twice."""
    tenant = _tenant()
    server = await _connected(tenant)
    far.stream_for["tools/call"] = answer()

    assert (await _call(tenant)).error.message == SERVER_ANSWERED_ERROR

    assert far.methods().count("tools/call") == 1
    assert far.methods().count("initialize") == 1
    assert server.session_id == "session-1"
    assert server.status == ExternalMcpServerStatus.CONNECTED
    assert server.last_error is None


async def test_a_400_body_that_keeps_coming_isnt_read(far):
    tenant = _tenant()
    await _connected(tenant)
    endless = _Endless()
    far.stream_for["tools/call"] = httpx.Response(400, stream=endless)

    assert (await _call(tenant)).error.message == SERVER_ANSWERED_ERROR
    assert endless.sent == 0
    assert far.methods().count("tools/call") == 1


async def test_a_session_survives_another_callers_bad_request(far):
    tenant = _tenant()
    server = await _connected(tenant)
    far.stream_for["tools/call"] = httpx.Response(400, json={"error": "v must be a number"})
    assert (await _call(tenant)).success is False
    del far.stream_for["tools/call"]

    assert (await _call(tenant)).success is True

    assert far.requests[-1].headers["mcp-session-id"] == "session-1"
    assert server.session_id == "session-1"
    assert far.sessions == 1


async def test_a_plain_400_says_nothing_in_the_listing_though_a_new_initialize_would_fail(far):
    """A server that holds one transport refuses a second initialize. A caller's bad request isn't an ended session."""
    tenant = _tenant()
    server = await _connected(tenant)
    far.stream_for["tools/call"] = httpx.Response(400, json={"error": "v must be a number"})
    far.on_initialize = _refusal("Invalid Request: Server already initialized")

    assert (await _call(tenant)).success is False

    assert far.methods().count("initialize") == 1
    assert server.status == ExternalMcpServerStatus.CONNECTED
    assert server.last_error is None


async def test_a_plain_400_leaves_what_a_failed_reopen_said_standing(far):
    """It shows nothing about the session either way: only a request that worked clears that."""
    tenant = _tenant()
    server = await _connected(tenant)
    far.expired.add("session-1")
    far.on_initialize = httpx.Response(503)
    await _call(tenant)
    said = server.last_error
    assert server.status == ExternalMcpServerStatus.ERROR
    far.expired.clear()  # the session has come back, so the ping is answered
    far.on_initialize = None
    far.stream_for["tools/call"] = httpx.Response(400, json={"error": "v must be a number"})

    await _call(tenant)

    assert server.status == ExternalMcpServerStatus.ERROR
    assert server.last_error == said


async def test_a_plain_400_to_a_request_sent_without_a_session_changes_nothing_either(far):
    """A reopen's initialize gave none this once, and the tool answers 400. It runs once and the listing stays."""
    tenant = _tenant()
    server = await _connected(tenant)
    far.expired.add("session-1")
    far.sessionless_initializes = 1
    await _call(tenant)
    assert server.session_id is None
    sessions = far.sessions
    far.requests.clear()
    far.stream_for["tools/call"] = httpx.Response(400, json={"error": "card declined after capture"})
    far.stream_for["ping"] = httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}})
    far.on_initialize = httpx.Response(500)

    assert (await _call(tenant)).error.message == SERVER_ANSWERED_ERROR

    assert far.methods() == ["tools/call", "ping"]
    assert far.sessions == sessions
    assert server.status == ExternalMcpServerStatus.CONNECTED
    assert server.last_error is None


async def test_tools_list_runs_nothing_so_any_400_gets_a_reopen_and_a_retry(far, monkeypatch):
    tenant = _tenant()
    server = await _connected(tenant)
    refused = []

    def refuse_once(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["method"] == "tools/list" and not refused:
            refused.append(True)
            far.requests.append(request)
            return httpx.Response(400, json={"error": "anything at all"})
        return far.handle(request)

    _route_to(monkeypatch, refuse_once)
    far.requests.clear()

    await external_agent_connector.rediscover("s", tenant)

    assert "ping" not in far.methods()
    assert far.methods().count("tools/list") == 2
    assert server.session_id == "session-3"  # a rediscovery opens its own, and the 400 costs one more
    assert server.status == ExternalMcpServerStatus.CONNECTED


async def test_concurrent_calls_on_an_ended_session_share_one_reopen(far):
    tenant = _tenant()
    server = await _connected(tenant)
    far.expired.add("session-1")

    results = await asyncio.gather(*(_call(tenant) for _ in range(8)))

    assert [r.error for r in results if not r.success] == []
    assert far.sessions == 2
    assert far.methods().count("initialize") == 2
    assert server.session_id == "session-2"


async def test_calls_waiting_on_a_reopen_that_fails_share_its_failure(far, monkeypatch):
    tenant = _tenant()
    server = await _connected(tenant)
    far.expired.add("session-1")
    far.on_initialize = httpx.Response(503)
    far.requests.clear()
    initializing, release = asyncio.Event(), asyncio.Event()

    async def slow_initialize(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["method"] == "initialize":
            initializing.set()
            await release.wait()
        return far.handle(request)

    _route_to(monkeypatch, slow_initialize)
    calls = [asyncio.create_task(_call(tenant)) for _ in range(8)]
    await initializing.wait()
    await asyncio.wait(calls, timeout=0.2)  # the others' 404s arrive and they wait on the reopen
    release.set()

    results = await asyncio.gather(*calls)

    assert [r.error.message for r in results] == [SERVER_ANSWERED_ERROR] * 8
    assert far.methods().count("initialize") == 1
    assert server.last_error

    far.on_initialize = None
    assert (await _call(tenant)).success is True
    assert far.methods().count("initialize") == 2


async def _a_reopen_cut_off_with_calls_waiting(far, monkeypatch, tenant: str, waiting: int) -> tuple[ExternalMcpServer, list, list[asyncio.Task]]:
    """One call's initialize hangs and is cancelled, as its caller's own limit does, with others waiting on it."""
    server = await _connected(tenant)
    far.expired.add("session-1")
    initializes = []
    initializing, never = asyncio.Event(), asyncio.Event()

    async def first_initialize_hangs(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["method"] == "initialize":
            initializes.append(request)
            if len(initializes) == 1:
                initializing.set()
                await never.wait()
        return far.handle(request)

    _route_to(monkeypatch, first_initialize_hangs)
    args = {"name": "lookup", "arguments": {}}
    first = asyncio.create_task(external_agent._request(server, "tools/call", args))
    await initializing.wait()
    calls = [asyncio.create_task(external_agent._request(server, "tools/call", args)) for _ in range(waiting)]
    await asyncio.wait(calls, timeout=0.2)
    first.cancel()
    return server, initializes, calls


async def test_a_call_waiting_on_a_reopen_cut_off_by_its_callers_limit_runs_its_own_initialize(far, monkeypatch):
    """A cancel is the caller's own and says nothing about the server, which may be fine."""
    server, initializes, calls = await _a_reopen_cut_off_with_calls_waiting(far, monkeypatch, _tenant(), 3)

    answers = await asyncio.gather(*calls)

    assert all("result" in answer for answer in answers)
    assert len(initializes) == 2
    assert server.session_id == "session-2"
    assert server.status == ExternalMcpServerStatus.CONNECTED
    assert server.last_error is None
    assert server._failed_reopen is None


async def test_after_a_cancel_the_next_call_asks_and_the_rest_share_what_the_server_said(far, monkeypatch):
    far.on_initialize = None
    server, initializes, calls = await _a_reopen_cut_off_with_calls_waiting(far, monkeypatch, _tenant(), 3)
    far.on_initialize = httpx.Response(503)

    results = await asyncio.gather(*calls, return_exceptions=True)

    assert [type(r) for r in results] == [httpx.HTTPStatusError] * 3
    assert len(initializes) == 2
    assert server.status == ExternalMcpServerStatus.ERROR


async def test_an_initialize_past_the_requests_own_limit_is_the_servers_and_is_shared(far, monkeypatch):
    """Unlike a caller's limit, this says the server didn't answer."""
    tenant = _tenant()
    server = await _connected(tenant)
    far.expired.add("session-1")
    never = asyncio.Event()
    initializes = []

    async def initialize_hangs(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["method"] == "initialize":
            initializes.append(request)
            await never.wait()
        return far.handle(request)

    _route_to(monkeypatch, initialize_hangs)
    monkeypatch.setattr(settings, "mcp_external_timeout_seconds", 0.3)

    results = await asyncio.gather(*(_call(tenant) for _ in range(3)))

    assert [r.error.message for r in results] == [COULDNT_REACH] * 3
    assert len(initializes) == 1
    assert server.status == ExternalMcpServerStatus.ERROR


async def test_a_call_arriving_after_a_failed_reopen_tries_again(far):
    tenant = _tenant()
    await _connected(tenant)
    far.expired.add("session-1")
    far.on_initialize = httpx.Response(503)
    far.requests.clear()

    await _call(tenant)
    await _call(tenant)

    assert far.methods().count("initialize") == 2


async def test_the_next_request_that_works_clears_what_a_failed_reopen_set(far, monkeypatch):
    """One odd 404 with the session still good: no reopen follows to clear it, and the calls are working."""
    tenant = _tenant()
    server = await _connected(tenant)
    far.on_initialize = httpx.Response(503)
    answered_404 = []

    def one_odd_404(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["method"] == "tools/call" and not answered_404:
            answered_404.append(True)
            return httpx.Response(404)
        return far.handle(request)

    _route_to(monkeypatch, one_odd_404)

    assert (await _call(tenant)).success is False
    assert server.status == ExternalMcpServerStatus.ERROR

    assert (await _call(tenant)).success is True
    assert server.session_id == "session-1"
    assert server.status == ExternalMcpServerStatus.CONNECTED
    assert server.last_error is None


async def _with_failed_rediscovery(far, tenant: str) -> tuple[ExternalMcpServer, str | None]:
    server = await _connected(tenant)
    far.stream_for["tools/list"] = httpx.Response(500)
    with pytest.raises(httpx.HTTPStatusError):
        await external_agent_connector.rediscover("s", tenant)
    assert server.status == ExternalMcpServerStatus.ERROR
    return server, server.last_error


async def test_a_reopen_and_a_working_call_leave_a_failed_rediscovery_standing(far):
    tenant = _tenant()
    server, said = await _with_failed_rediscovery(far, tenant)
    far.expired.add("session-2")  # the failed rediscovery opened this one

    assert (await _call(tenant)).success is True
    assert (await _call(tenant)).success is True

    assert server.session_id == "session-3"
    assert (server.status, server.last_error) == (ExternalMcpServerStatus.ERROR, said)

    del far.stream_for["tools/list"]
    await external_agent_connector.rediscover("s", tenant)
    assert (server.status, server.last_error) == (ExternalMcpServerStatus.CONNECTED, None)


async def test_a_failed_reopen_doesnt_replace_a_failed_rediscoverys_error(far):
    tenant = _tenant()
    server, said = await _with_failed_rediscovery(far, tenant)
    far.expired.add("session-2")
    far.on_initialize = httpx.Response(503)

    assert (await _call(tenant)).success is False
    assert (server.status, server.last_error) == (ExternalMcpServerStatus.ERROR, said)

    far.on_initialize = None
    assert (await _call(tenant)).success is True
    assert (server.status, server.last_error) == (ExternalMcpServerStatus.ERROR, said)


async def test_a_call_answered_404_after_another_call_reopened_uses_the_new_session(far, monkeypatch):
    """What it decides from is the session it sent: by the time this one's 404 arrives, the server holds a good one."""
    tenant = _tenant()
    server = await _connected(tenant)
    far.expired.add("session-1")
    first_is_out, release = asyncio.Event(), asyncio.Event()

    async def slow_404(request: httpx.Request) -> httpx.Response:
        is_call = json.loads(request.content)["method"] == "tools/call"
        if is_call and request.headers["mcp-session-id"] == "session-1" and not first_is_out.is_set():
            first_is_out.set()
            await release.wait()
        return far.handle(request)

    _route_to(monkeypatch, slow_404)
    slow = asyncio.create_task(_call(tenant))
    await first_is_out.wait()
    assert (await _call(tenant)).success is True
    assert server.session_id == "session-2"
    release.set()

    assert (await slow).success is True
    assert far.sessions == 2


async def test_a_plain_json_rpc_server_still_works(monkeypatch, answers):
    answers["mcp.example.com"] = [PUBLIC]
    plain = PlainFar()
    _route_to(monkeypatch, plain.handle)
    tenant = _tenant()

    tools = await external_agent_connector.connect(_server(tenant))
    result = await _call(tenant)

    assert [t.name for t in tools] == ["lookup"]
    assert result.success is True, result.error
    assert plain.methods == ["initialize", "tools/list", "tools/call"]


@pytest.mark.parametrize("status", [400, 404, 405, 500])
async def test_a_plain_server_that_answers_initialize_with_an_http_error_still_works(monkeypatch, answers, status):
    """It worked before there was a handshake: tools/list decides, as it does for a JSON-RPC error."""
    answers["mcp.example.com"] = [PUBLIC]
    plain = PlainFar(unknown_method_status=status)
    _route_to(monkeypatch, plain.handle)
    tenant = _tenant()

    tools = await external_agent_connector.connect(_server(tenant))
    result = await _call(tenant)

    assert [t.name for t in tools] == ["lookup"]
    assert result.success is True, result.error
    assert plain.methods == ["initialize", "tools/list", "tools/call"]


@pytest.mark.parametrize("answer", [
    httpx.Response(200, text="unknown method", headers={"Content-Type": "text/plain"}),
    httpx.Response(200),
    httpx.Response(200, text="<html>hello</html>", headers={"Content-Type": "text/html"}),
    httpx.Response(200, text="data: no answer here\n\n", headers={"Content-Type": "text/event-stream"}),
    httpx.RemoteProtocolError("dropped"),
    httpx.ReadError("reset"),
], ids=["text", "empty", "html", "stream-without-the-answer", "dropped", "reset"])
async def test_a_plain_server_that_cant_answer_initialize_still_works(monkeypatch, answers, answer):
    """It worked before there was a handshake: an answer that isn't one, or a dropped connection, leaves tools/list to decide."""
    answers["mcp.example.com"] = [PUBLIC]
    plain = PlainFar(on_initialize=answer)
    _route_to(monkeypatch, plain.handle)
    tenant = _tenant()

    tools = await external_agent_connector.connect(_server(tenant))
    result = await _call(tenant)

    assert [t.name for t in tools] == ["lookup"]
    assert result.success is True, result.error
    assert plain.methods == ["initialize", "tools/list", "tools/call"]


async def test_a_server_that_is_down_is_still_a_failed_connection(monkeypatch, answers):
    answers["mcp.example.com"] = [PUBLIC]

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    _route_to(monkeypatch, down)

    with pytest.raises(httpx.ConnectError):
        await external_agent_connector.connect(_server(_tenant()))


@pytest.mark.parametrize("status", [400, 404, 405, 500])
async def test_an_http_error_on_the_notification_leaves_tools_list_to_decide(far, caplog, status):
    far.stream_for["notifications/initialized"] = httpx.Response(status)
    tenant = _tenant()

    with caplog.at_level(logging.WARNING, logger=external_agent.__name__):
        tools = await external_agent_connector.connect(_server(tenant))

    assert [t.name for t in tools] == ["lookup"]
    assert far.methods() == ["initialize", "notifications/initialized", "tools/list"]
    assert str(status) in caplog.text


async def test_a_connection_dropped_on_the_notification_leaves_tools_list_to_decide(far, monkeypatch):
    def drops(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["method"] == "notifications/initialized":
            raise httpx.RemoteProtocolError("dropped")
        return far.handle(request)

    _route_to(monkeypatch, drops)

    assert [t.name for t in await external_agent_connector.connect(_server(_tenant()))] == ["lookup"]


@pytest.mark.parametrize("status", [401, 403])
async def test_a_refused_login_on_the_notification_is_a_failed_connection(far, status):
    far.stream_for["notifications/initialized"] = httpx.Response(status)

    with pytest.raises(httpx.HTTPStatusError):
        await external_agent_connector.connect(_server(_tenant()))

    assert far.methods() == ["initialize", "notifications/initialized"]


@pytest.mark.parametrize("status", [401, 403])
async def test_a_refused_login_is_a_failed_connection(far, status):
    far.on_initialize = httpx.Response(status)

    with pytest.raises(httpx.HTTPStatusError):
        await external_agent_connector.connect(_server(_tenant()))

    assert far.methods() == ["initialize"]


async def test_a_server_that_refuses_both_is_a_failed_connection(monkeypatch, answers):
    answers["mcp.example.com"] = [PUBLIC]
    seen: list[str] = []

    def refuse(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content)["method"])
        return httpx.Response(404)

    _route_to(monkeypatch, refuse)
    with pytest.raises(httpx.HTTPStatusError):
        await external_agent_connector.connect(_server(_tenant()))

    assert seen == ["initialize", "tools/list"]


# --- how much of an answer is read -----------------------------------------------------------


class _Endless(httpx.AsyncByteStream):
    """A body that keeps coming, and how much of it was asked for."""

    def __init__(self, chunk: bytes = b"a" * 65536, then_hang: bool = False) -> None:
        self.chunk = chunk
        self.then_hang = then_hang
        self.sent = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        while True:
            if self.then_hang and self.sent:
                await asyncio.Event().wait()
            self.sent += len(self.chunk)
            yield self.chunk


async def test_reading_an_answer_stops_at_the_limit_when_registering(mcp_client, far):
    endless = _Endless(b'{"result":{"tools":[' + b" " * 65536)
    far.stream_for["tools/list"] = httpx.Response(200, stream=endless, headers={"Content-Type": "application/json"})
    admin = await _bearer(Role.ADMIN, _tenant())

    resp = await mcp_client.post("/api/mcp/servers", json={"name": "big", "url": URL}, headers=admin)

    assert resp.status_code == 502
    assert endless.sent <= external_agent.MAX_ANSWER_BYTES + 2 * len(endless.chunk)


async def test_reading_an_answer_stops_at_the_limit_on_a_tool_call(far):
    tenant = _tenant()
    await external_agent_connector.connect(_server(tenant))
    endless = _Endless()
    far.stream_for["tools/call"] = httpx.Response(200, stream=endless, headers={"Content-Type": "application/json"})

    result = await _call(tenant)

    assert result.success is False
    assert result.error.message == SERVER_ANSWERED_ERROR
    assert endless.sent <= external_agent.MAX_ANSWER_BYTES + 2 * len(endless.chunk)


async def test_an_event_stream_has_the_same_limit(far):
    tenant = _tenant()
    await external_agent_connector.connect(_server(tenant))
    endless = _Endless(b": keeping this open\n\n" * 3000)
    far.stream_for["tools/call"] = httpx.Response(200, stream=endless, headers={"Content-Type": "text/event-stream"})

    result = await _call(tenant)

    assert result.success is False
    assert endless.sent <= external_agent.MAX_ANSWER_BYTES + 2 * len(endless.chunk)


async def test_an_answer_that_keeps_arriving_is_stopped_by_the_time_limit(far, monkeypatch):
    monkeypatch.setattr(settings, "mcp_external_timeout_seconds", 0.05)
    endless = _Endless(b"{", then_hang=True)
    far.stream_for["tools/list"] = httpx.Response(200, stream=endless, headers={"Content-Type": "application/json"})

    with pytest.raises(asyncio.TimeoutError):
        await external_agent_connector.connect(_server(_tenant()))


async def test_a_tool_call_past_the_time_limit_says_it_couldnt_reach_the_server(far, monkeypatch):
    tenant = _tenant()
    await external_agent_connector.connect(_server(tenant))
    monkeypatch.setattr(settings, "mcp_external_timeout_seconds", 0.05)
    far.stream_for["tools/call"] = httpx.Response(
        200, stream=_Endless(b"{", then_hang=True), headers={"Content-Type": "application/json"},
    )

    result = await _call(tenant)

    assert result.success is False
    assert result.error.message == COULDNT_REACH


async def test_a_compressed_answer_isnt_read(far):
    """A small compressed body can be any size once read, so none is asked for and none is opened."""
    tenant = _tenant()
    await external_agent_connector.connect(_server(tenant))
    far.stream_for["tools/call"] = httpx.Response(200, stream=httpx.ByteStream(b"\x1f\x8b not read"), headers={
        "Content-Type": "application/json", "Content-Encoding": "gzip",
    })

    result = await _call(tenant)

    assert result.success is False
    assert result.error.message == SERVER_ANSWERED_ERROR
    assert far.requests[0].headers["accept-encoding"] == "identity"


async def test_a_server_with_too_many_tools_isnt_registered(mcp_client, far):
    tenant = _tenant()
    far.tools = [{**TOOL, "name": f"t{n}"} for n in range(external_agent.MAX_TOOLS + 1)]
    admin = await _bearer(Role.ADMIN, tenant)

    resp = await mcp_client.post("/api/mcp/servers", json={"name": "many", "url": URL}, headers=admin)

    assert resp.status_code == 502
    assert capability_registry.tools_by_agent(tenant).get("external:many") is None


async def test_a_tool_with_too_many_arguments_is_skipped(far):
    tenant = _tenant()
    wide = {"type": "object", "properties": {f"p{n}": {"type": "string"} for n in range(external_agent.MAX_TOOL_ARGUMENTS + 1)}}
    far.tools = [TOOL, {**TOOL, "name": "wide", "inputSchema": wide}]

    await external_agent_connector.connect(_server(tenant))

    names = [t.name for t in capability_registry.get_tools("external:s", tenant_id=tenant)]
    assert names == ["lookup"]


async def test_a_tenant_can_hold_only_so_many_servers(mcp_client, far, monkeypatch):
    monkeypatch.setattr(external_agent, "MAX_SERVERS_PER_TENANT", 2)
    tenant = _tenant()
    admin = await _bearer(Role.ADMIN, tenant)
    for name in ("one", "two"):
        assert (await mcp_client.post("/api/mcp/servers", json={"name": name, "url": URL}, headers=admin)).status_code == 200

    resp = await mcp_client.post("/api/mcp/servers", json={"name": "three", "url": URL}, headers=admin)

    assert resp.status_code == 409
    assert external_agent_connector.get_server("three", tenant) is None
    other = await _bearer(Role.ADMIN, _tenant())
    assert (await mcp_client.post("/api/mcp/servers", json={"name": "three", "url": URL}, headers=other)).status_code == 200


# --- the tools it offers -----------------------------------------------------------------------


@pytest.mark.parametrize("description", ["Get time", "no args", "", None])
async def test_a_short_description_gets_the_fallback_text(mcp_client, far, description):
    tenant = _tenant()
    tool = {"name": "short", "inputSchema": {"type": "object", "properties": {}}}
    if description is not None:
        tool["description"] = description
    far.tools = [tool]
    admin = await _bearer(Role.ADMIN, tenant)

    resp = await mcp_client.post("/api/mcp/servers", json={"name": "s", "url": URL}, headers=admin)

    assert resp.status_code == 200, resp.text
    [registered] = capability_registry.get_tools("external:s", tenant_id=tenant)
    assert registered.description == "External tool: short"


async def test_a_long_description_is_cut_rather_than_refused(far):
    tenant = _tenant()
    far.tools = [{**TOOL, "description": "x" * 5000}]

    await external_agent_connector.connect(_server(tenant))

    [registered] = capability_registry.get_tools("external:s", tenant_id=tenant)
    assert len(registered.description) == 500


@pytest.mark.parametrize("bad", [
    {"name": "n" * 500, "description": "A name too long to be a tool's", "inputSchema": {}},
    {"description": "No name at all, which no tool can be"},
    {"name": "wrong_schema", "description": "Its input schema isn't an object", "inputSchema": 5},
    {"name": "wrong_props", "description": "Its properties aren't an object", "inputSchema": {"properties": 5}},
    {"name": "field_clash", "description": "An argument pydantic can't hold", "inputSchema": {"properties": {"model_config": {"type": "string"}}}},
    "not a tool at all",
])
async def test_a_tool_that_cant_be_built_is_skipped_with_a_warning_and_the_rest_register(far, caplog, bad):
    tenant = _tenant()
    far.tools = [TOOL, bad]

    with caplog.at_level(logging.WARNING, logger="agenttel_server.mcp.external_agent"):
        tools = await external_agent_connector.connect(_server(tenant))

    assert [t.name for t in tools] == ["lookup"]
    assert [t.name for t in capability_registry.get_tools("external:s", tenant_id=tenant)] == ["lookup"]
    assert "skipped" in caplog.text
    assert external_agent_connector.get_server("s", tenant).tools_discovered == 1


# --- what is pasted ------------------------------------------------------------------------------


@pytest.mark.parametrize("pasted", [f"{URL} ", f" {URL}\n", f"\t{URL}\r\n"])
async def test_a_pasted_url_is_sent_as_it_was_checked(mcp_client, far, pasted):
    tenant = _tenant()
    admin = await _bearer(Role.ADMIN, tenant)

    resp = await mcp_client.post("/api/mcp/servers", json={"name": "p", "url": pasted}, headers=admin)

    assert resp.status_code == 200, resp.text
    assert external_agent_connector.get_server("p", tenant).url == URL
    assert all(str(r.url).endswith("/mcp") for r in far.requests)


async def test_a_failed_attempt_doesnt_hold_the_name(mcp_client, far, answers):
    tenant = _tenant()
    admin = await _bearer(Role.ADMIN, tenant)
    missing = {"name": "n", "url": "http://nowhere.example.com/mcp"}

    assert (await mcp_client.post("/api/mcp/servers", json=missing, headers=admin)).status_code == 502
    assert external_agent_connector.get_server("n", tenant) is None
    assert (await mcp_client.get("/api/mcp/servers", headers=admin)).json()["data"] == []

    resp = await mcp_client.post("/api/mcp/servers", json={"name": "n", "url": URL}, headers=admin)
    assert resp.status_code == 200, resp.text


async def test_a_failed_rediscovery_keeps_the_server_and_says_it_failed(mcp_client, far):
    tenant = _tenant()
    admin = await _bearer(Role.ADMIN, tenant)
    assert (await mcp_client.post("/api/mcp/servers", json={"name": "n", "url": URL}, headers=admin)).status_code == 200
    far.stream_for["tools/list"] = httpx.Response(500)
    far.expired.clear()

    assert (await mcp_client.post("/api/mcp/servers/n/rediscover", headers=admin)).status_code == 502

    [row] = (await mcp_client.get("/api/mcp/servers", headers=admin)).json()["data"]
    assert row["status"] == "error"
    assert row["last_error"]


# --- a login and a token -----------------------------------------------------------------------


async def test_a_url_with_a_login_and_a_token_is_refused(mcp_client, far):
    tenant = _tenant()
    admin = await _bearer(Role.ADMIN, tenant)

    resp = await mcp_client.post("/api/mcp/servers", json={
        "name": "both", "url": "http://svc:PASS@mcp.example.com/mcp", "auth_token": "BEARER",
    }, headers=admin)

    assert resp.status_code == 422
    assert resp.json()["error"]["field"] == "url"
    assert "PASS" not in resp.text
    assert "BEARER" not in resp.text
    assert far.requests == []
    assert external_agent_connector.get_server("both", tenant) is None


async def test_a_token_alone_is_sent_as_a_bearer_and_a_login_alone_as_basic(mcp_client, far):
    admin = await _bearer(Role.ADMIN, _tenant())

    await mcp_client.post("/api/mcp/servers", json={"name": "t", "url": URL, "auth_token": "BEARER"}, headers=admin)
    assert far.requests[-1].headers["authorization"] == "Bearer BEARER"

    await mcp_client.post("/api/mcp/servers", json={"name": "l", "url": "http://svc:PASS@mcp.example.com/mcp"}, headers=admin)
    assert far.requests[-1].headers["authorization"].startswith("Basic ")


# --- a tool's own failure ------------------------------------------------------------------------


async def test_a_tool_that_says_it_failed_is_a_failure(mcp_client, far, caplog):
    tenant = _tenant()
    admin = await _bearer(Role.ADMIN, tenant)
    assert (await mcp_client.post("/api/mcp/servers", json={"name": "s", "url": URL}, headers=admin)).status_code == 200
    far.tool_answer = {"isError": True, "content": [{"type": "text", "text": "THEIR-INTERNAL-PATH"}]}

    with caplog.at_level(logging.DEBUG):
        resp = await mcp_client.post("/mcp", json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "external:s/lookup", "arguments": {}},
        }, headers=admin)

    assert resp.json()["error"]["message"] == SERVER_ANSWERED_ERROR
    assert "THEIR-INTERNAL-PATH" not in resp.text
    assert "THEIR-INTERNAL-PATH" not in caplog.text


# --- the operator's file ---------------------------------------------------------------------------


@pytest.mark.parametrize("config", [
    {"servers": [{"name": "broken"}]},
    {"servers": [{"name": "broken", "url": 5}]},
    {"servers": [{"url": "http://mcp.example.com/mcp"}]},
    {"servers": ["not an entry"]},
    {"servers": "x"},
    {"servers": 5},
    [],
    "x",
    5,
])
async def test_a_malformed_config_file_is_logged_and_doesnt_stop_startup(far, tmp_path, monkeypatch, caplog, config):
    path = tmp_path / "mcp_servers.json"
    path.write_text(json.dumps(config))
    monkeypatch.setattr(settings, "mcp_servers_config_path", str(path))

    with caplog.at_level(logging.ERROR, logger="agenttel_server.mcp.startup"):
        await reconnect_external_mcp_servers()

    assert caplog.records


async def test_a_bad_entry_doesnt_stop_the_good_ones(far, tmp_path, monkeypatch):
    tenant = _tenant()
    path = tmp_path / "mcp_servers.json"
    path.write_text(json.dumps({"servers": [
        {"name": "broken"},
        {"name": "both", "url": "http://svc:PASS@10.0.0.5/mcp", "auth_token": "T", "tenant_id": tenant},
        {"name": "ci", "url": "http://10.0.0.5:8091/mcp", "tenant_id": tenant},
    ]}))
    monkeypatch.setattr(settings, "mcp_servers_config_path", str(path))

    await reconnect_external_mcp_servers()

    assert external_agent_connector.get_server("ci", tenant).status.value == "connected"
    assert external_agent_connector.get_server("both", tenant) is None


async def test_a_file_server_that_is_down_stays_listed_with_its_failure(tmp_path, monkeypatch):
    tenant = _tenant()

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    _route_to(monkeypatch, down)
    path = tmp_path / "mcp_servers.json"
    path.write_text(json.dumps({"servers": [{"name": "ci", "url": "http://10.0.0.5/mcp", "tenant_id": tenant}]}))
    monkeypatch.setattr(settings, "mcp_servers_config_path", str(path))

    await reconnect_external_mcp_servers()

    assert external_agent_connector.get_server("ci", tenant).status.value == "error"
