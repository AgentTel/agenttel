"""Connector for external MCP servers.

Discovers tools from external MCP servers and registers them in capability_registry, for
that tenant's callers of ``POST /mcp``.

**Their tools are only for POST /mcp.** No built-in agent and no chat picks or runs one, not
even for the tenant that registered it: an operator calls one by name.

Flow:
1. Check the URL's destination (platform/destinations.py)
2. Connect, pinned to the checked address, open a session (initialize, notifications/initialized)
   and call tools/list to discover available tools
3. For each tool: create a proxy handler and register in capability_registry. One that can't be
   built is skipped with a warning, and a description too short for AgentTool gets the fallback text.
   Over POST /mcp each is named "ext_<server>_<tool>" (models/capabilities.py mcp_tool_name), and one
   whose name another of the tenant's tools has, or that MCP can't hold, is skipped with a warning too
4. Proxy handler checks again and makes tools/call to external server on invocation, through the
   action gate (platform/actions.py): a call is the action ``call_external_tool`` of the server's
   agent (``external:<name>``), and the audit log has its one row:

       a tool the server marks readOnlyHint: true, on a server an admin trusts for its hints
                     ──▶ runs at once, as auto-approve (the deny list and caps still apply). A hint is
                         the server's word (the MCP spec: untrusted unless the server is), so it counts
                         only once an admin says so, and it's off until then
       any other ──▶ the server's policy, which a tenant admin sets beside it
                     (PUT /api/mcp/servers/{name}/policy, with trust_read_only_hints; require-approval
                     until one does, whatever AGENT_DEFAULT_POLICY says, and again, hints untrusted,
                     once the name points at another URL)
                       require-approval ──▶ a request; approved, it runs then, if the server of that
                                            name is still at that URL and still has the tool, and its
                                            answer (redacted, capped) is kept on the row of that run,
                                            for the person who asked, operators and admins to read
                                            (api/audit.py)
                       auto-approve ──▶ runs now; its answer goes back to the caller, never into the row
                       record-only ──▶ only recorded

   What's kept of the arguments, on the row and the request, is redacted and capped
   (platform/redaction.py); a request also holds them sealed (platform/secret_box.py), to run with
   once approved, on no row, and gone from it once it's decided or closed (models/approval.py
   HELD_PARAMS). Arguments too large to hold for a person fail, with their one row. The gate and its row have time of their own outside the tool's limit, so a call
   that reached the server always gets its row

What it speaks: MCP's Streamable HTTP as a client does for a request and its answer, in JSON or
as a stream of events, with the session and protocol version the server gave. It opens no stream
of its own for what the server wants to send unasked, and it doesn't follow a tools/list cursor.

Sessions:

    connecting ─▶ initialize answers, with or without a session ──▶ that's what is held
                  a JSON-RPC or HTTP error, an answer it can't read, a dropped connection,
                  all on initialize, or any of the last two on notifications/initialized
                                     ──▶ a plain JSON-RPC server: tools/list decides
                  a refused login (401, 403) on either ──▶ a failed connection
    a request ─▶ a 404 to one that sent a session ──▶ reopened once, then tried once more
                 a 400, to one that sent a session or from a server that has given one:
                   tools/list, which runs nothing ──▶ reopened once, then tried once more
                   tools/call ──▶ a ping in the same session, which runs nothing. A server can run a tool
                   and then answer 400, and a body's words can be a tool's own, so they aren't read
                     answered, a JSON-RPC error included ──▶ taken as the session being alive, so the 400 is the
                     call's own: a failed call, not sent again, session and listing as they were
                     refused with a 400 or 404 ──▶ the session has gone: reopened once, sent once more, logged
                     failed, past its short limit, any other status ──▶ nobody knows: a failed call, not sent again
                 what's left: a server that runs a tool, answers 400 and also refuses a ping in a live
                 session runs it twice, and so does a session that ends between the tool's answer and the
                 ping. A server that answers a ping without checking the session keeps failing until a rediscovery
    a reopen ──▶ one at a time per server, and the calls that waited share what the server said
                 what is held stays until a new initialize has answered, so a failed reopen costs
                 those calls and says so in status and last_error, unless a failed rediscovery
                 already does. The next call tries again, and the next request that works clears it
                 its own limit is a little under the tool's, so a server's silence arrives as that
                 and is recorded the same way. A caller's cancel or its own time limit says nothing
                 about the server, so it changes none of that, and the next call waiting runs its own initialize

How much it takes: an answer is read up to ``MAX_ANSWER_BYTES`` and the configured time, and
beyond either it is a failed answer. Nothing compressed is asked for or opened. A server offers
at most ``MAX_TOOLS`` tools of ``MAX_TOOL_ARGUMENTS`` arguments, and a tenant holds at most
``MAX_SERVERS_PER_TENANT`` servers. One tenant's admin must not be able to run the shared
backend out of memory.

A server belongs to the tenant that registered it: it is kept by (tenant, name), so two
tenants can use one name, and its tools are registered for that tenant alone. Its tools
say nothing about what they change, so they count as writes.

Where a server may be: a tenant's can't be a private or internal address unless the install
lists it in ``MCP_ALLOWED_PRIVATE_DESTINATIONS``, and no connection follows a redirect. A
server in the operator's ``mcp_servers_config_path`` file is the operator's own, so its
address isn't checked or pinned; it still follows no redirect.

What a failure says: a fixed sentence, and the log gets the error's type and any status. An
exception's text can hold the URL or its token, and a server's own error text is its own.
"""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import logging
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from typing import Any, NamedTuple, Optional

import httpx

from agenttel_server import __version__
from agenttel_server.agents.capabilities import capability_registry
from agenttel_server.config import settings
from agenttel_server.mcp.models import ExternalMcpServer, ExternalMcpServerStatus, McpToolSchema
from agenttel_server.models.agent import AgentConfig, AgentPolicy
from agenttel_server.models.approval import SEALED_PARAM
from agenttel_server.models.capabilities import (
    EXTERNAL_AGENT_PREFIX,
    MCP_CALLER,
    AgentTool,
    ToolCallContext,
    ToolFailedError,
    ToolSideEffect,
)
from agenttel_server.platform.actions import (
    action_message,
    execute_or_propose,
    register_action_handler,
    run_action,
)
from agenttel_server.platform.approval import register_executor
from agenttel_server.platform.destinations import (
    MCP_ALLOWLIST,
    DestinationRefusedError,
    check_url,
    delivery_client,
)
from agenttel_server.platform.gate_scope import gate_only
from agenttel_server.platform.redaction import stored

logger = logging.getLogger(__name__)

# The exception's own text can hold the URL, its token or an internal address: it goes to
# the log, and the listing says this.
_CONNECT_FAILED = "Couldn't connect to the server or read its tools"
_REOPEN_FAILED = "The server's session ended and a new one couldn't be opened"
SERVER_ANSWERED_ERROR = "The server answered with an error"
COULDNT_REACH = "Couldn't reach the server"
NOT_CONNECTED = "That MCP server isn't connected now, so the call wasn't made"
# What a call the gate holds for a person answers (platform/actions.py execute_or_propose)
AWAITING_APPROVAL = "This call waits for a person's approval on the Approvals page"
# The action type of a call to a tool of an external server: the agent's policy decides (platform/policy.py)
CALL_EXTERNAL_TOOL = "call_external_tool"
# Why an approved call wasn't made
SERVER_MOVED = "That MCP server's name points at another address now, so the call wasn't made"
TOOL_GONE = "That MCP server doesn't offer this tool now, so the call wasn't made"
ARGUMENTS_UNREADABLE = "This call's arguments can't be read back, so it wasn't made"
ARGUMENTS_TOO_LARGE = "These arguments are too large to hold for a person's approval"
# What anything but a person over POST /mcp is told: no agent or chat calls an external tool
NOT_FOR_AGENTS = "An external server's tools are only for a person calling them over /mcp"
# The policies a tenant admin can give a server (PUT /api/mcp/servers/{name}/policy)
SERVER_POLICIES = (AgentPolicy.REQUIRE_APPROVAL.value, AgentPolicy.AUTO_APPROVE.value, AgentPolicy.RECORD_ONLY.value)
# What's kept of a call's arguments on its row and request, and of an approved call's answer on its row
MAX_STORED_ARGUMENT_BYTES = 4 * 1024
MAX_STORED_ANSWER_BYTES = 16 * 1024
# The arguments a request holds sealed, to run with once approved
MAX_HELD_ARGUMENT_BYTES = 64 * 1024
# The gate's own time, on top of the tool's: the policy read, the request or the row
_GATE_SECONDS = 10.0
# AgentTool's limits on a description.
_MIN_DESCRIPTION, _MAX_DESCRIPTION = 10, 500


# What one server, or one tenant's servers, can make this process hold.
MAX_ANSWER_BYTES = 5 * 1024 * 1024
MAX_TOOLS = 256
MAX_TOOL_ARGUMENTS = 100
MAX_SERVERS_PER_TENANT = 50

_PROTOCOL_VERSION = "2025-06-18"
_MAX_HEADER_VALUE = 512
_REFUSED_LOGIN = (401, 403)
# A connection that went away during an exchange: not one that was never made, or ran out of time.
_DROPPED = (httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError)
# What a ping refused in these says: the session it was sent in has gone.
_SESSION_GONE = (400, 404)
# A ping's limit and a reopen's, as shares of the time limit a tool's call has. Together they leave room for
# the 400 that led to them, so a server's silence arrives as that, before the caller's own limit ends the call.
_PING_SHARE, _MAX_PING_SECONDS = 0.1, 2.0
_REOPEN_SHARE = 0.85
# Each request of a session needs an id of its own.
_request_ids = itertools.count(1)


class _BadAnswerError(ValueError):
    """An answer this client won't read: too large, compressed, or a stream that ended without the answer."""


class _TooManyToolsError(ValueError):
    """A server offering more tools than ``MAX_TOOLS``."""


class _Session(NamedTuple):
    """What a server gave at initialize, to send back on each request."""

    id: str | None = None
    protocol_version: str | None = None


def _held(server: ExternalMcpServer) -> _Session:
    return _Session(server.session_id, server.protocol_version)


def _hold(server: ExternalMcpServer, session: _Session) -> None:
    server.session_id, server.protocol_version = session
    server._gave_a_session = server._gave_a_session or session.id is not None


def _agent_id(server_name: str) -> str:
    return f"{EXTERNAL_AGENT_PREFIX}{server_name}"


def server_ref(server: ExternalMcpServer) -> str:
    """Which server a name meant: a digest of its URL, which never shows the URL or a login in it."""
    return hashlib.sha256(server.url.encode("utf-8")).hexdigest()[:32]


class ServerPolicy(NamedTuple):
    """What an admin set for a server's calls: its policy, and whether its read-only hints are believed."""

    policy: str = AgentPolicy.REQUIRE_APPROVAL.value
    trust_read_only_hints: bool = False


async def server_settings(server: ExternalMcpServer) -> ServerPolicy:
    """What a tenant admin set for this server's calls, at the URL it's at now; require-approval, its hints not
    believed, when nobody has, or the name has been given to another URL since."""
    from agenttel_server.data.storage import storage

    saved = (await storage.list_agent_settings(server.tenant_id)).get(_agent_id(server.name))
    if saved is None or saved.params.get("server_ref") != server_ref(server) or saved.policy not in SERVER_POLICIES:
        return ServerPolicy()
    return ServerPolicy(saved.policy, saved.params.get("trust_read_only_hints") is True)


async def server_policy(server: ExternalMcpServer) -> str:
    """The policy for this server's calls (server_settings)."""
    return (await server_settings(server)).policy


async def save_server_policy(
    server: ExternalMcpServer, policy: str, updated_by: str | None, *, trust_read_only_hints: bool = False,
) -> None:
    """Keep what an admin set for this server's calls, at the URL it's at now (server_settings)."""
    from agenttel_server.data.storage import storage

    config = AgentConfig(
        policy=policy, params={"server_ref": server_ref(server), "trust_read_only_hints": trust_read_only_hints},
    )
    await storage.save_agent_settings(server.tenant_id, _agent_id(server.name), config, updated_by)


def failure_summary(exc: BaseException) -> str:
    """What the log says about a failure: its type and any status, never its text, which can hold the URL or its token."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"{type(exc).__name__} {exc.response.status_code}"
    return type(exc).__name__


def url_holds_login(url: str) -> bool:
    """Whether the URL carries a login, which httpx sends in place of any Authorization header."""
    try:
        return bool(httpx.URL(url).userinfo)
    except (httpx.InvalidURL, TypeError, ValueError):
        return False


def _headers(server: ExternalMcpServer, session: _Session) -> dict[str, str]:
    headers = {
        "Accept": "application/json, text/event-stream",
        "Accept-Encoding": "identity",
        "Content-Type": "application/json",
    }
    if server.auth_token:
        headers["Authorization"] = f"Bearer {server.auth_token}"
    if session.id:
        headers["Mcp-Session-Id"] = session.id
    if session.protocol_version:
        headers["MCP-Protocol-Version"] = session.protocol_version
    return headers


async def _limited(response: httpx.Response) -> AsyncIterator[bytes]:
    """The body of an answer, up to ``MAX_ANSWER_BYTES``. The check is on what is read, so it stops a body of any size."""
    read = 0
    async for chunk in response.aiter_bytes():
        read += len(chunk)
        if read > MAX_ANSWER_BYTES:
            raise _BadAnswerError("the answer is too large")
        yield chunk


def _event_answer(data: list[bytes], request_id: object) -> dict[str, Any] | None:
    """The answer to this request, if this event's data is it. A server may send other messages first."""
    try:
        message = json.loads(b"\n".join(data))
    except ValueError:
        return None
    if isinstance(message, dict) and message.get("id") == request_id and ("result" in message or "error" in message):
        return message
    return None


async def _answer_in_events(response: httpx.Response, request_id: object) -> dict[str, Any]:
    pending = b""
    data: list[bytes] = []
    async for chunk in _limited(response):
        *lines, pending = (pending + chunk).split(b"\n")
        for raw in lines:
            line = raw.rstrip(b"\r")
            if line.startswith(b"data:"):
                data.append(line[5:].removeprefix(b" "))
            elif not line:
                answer = _event_answer(data, request_id) if data else None
                data = []
                if answer is not None:
                    return answer
    raise _BadAnswerError("the stream ended without the answer")


async def _read_answer(response: httpx.Response, request_id: object) -> Any:
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        raise _BadAnswerError("the answer is compressed")  # a small body can be any size once opened
    if response.headers.get("content-type", "").lower().startswith("text/event-stream"):
        return await _answer_in_events(response, request_id)
    return json.loads(b"".join([chunk async for chunk in _limited(response)]))


async def _client_for(server: ExternalMcpServer, timeout: float) -> httpx.AsyncClient:
    """A tenant's server: the destination is checked, the connection pinned to a checked address.
    An operator's: neither. A redirect is an answer for both."""
    if server.operator_configured:
        return httpx.AsyncClient(timeout=timeout, follow_redirects=False)
    await check_url(server.url, MCP_ALLOWLIST)
    return delivery_client(timeout, MCP_ALLOWLIST)


async def _post(server: ExternalMcpServer, message: dict[str, Any], session: _Session) -> tuple[Any, httpx.Headers]:
    """One JSON-RPC message to a server, in this session: its parsed answer, or None for a notification, and the answer's headers.

    ``raise_for_status`` refuses a redirect, and an error's body isn't read.
    ``asyncio.TimeoutError`` past the time limit, which a server sending steadily never trips on httpx's own.
    """
    timeout = settings.mcp_external_timeout_seconds

    async def exchange() -> tuple[Any, httpx.Headers]:
        client = await _client_for(server, timeout)
        async with client, client.stream("POST", server.url, json=message, headers=_headers(server, session)) as response:
            response.raise_for_status()
            if "id" not in message:
                return None, response.headers
            return await _read_answer(response, message["id"]), response.headers

    return await asyncio.wait_for(exchange(), timeout)


def _header_value(value: object) -> str | None:
    """A value the server gave to send back in a header, when it can be one."""
    if isinstance(value, str) and value and len(value) <= _MAX_HEADER_VALUE and value.isascii() and value.isprintable():
        return value
    return None


async def _initialize(server: ExternalMcpServer) -> _Session:
    """The handshake: the session the server gives, none if it gives none. Raises when initialize
    doesn't answer with a result. What the server holds stays as it is, for the caller to replace."""
    body, headers = await _post(server, {
        "jsonrpc": "2.0",
        "id": next(_request_ids),
        "method": "initialize",
        "params": {
            "protocolVersion": _PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "agenttel", "version": __version__},
        },
    }, _Session())
    if not isinstance(body, dict) or body.get("error") is not None:
        raise _BadAnswerError("initialize didn't answer with a result")
    result = body.get("result")
    session = _Session(
        _header_value(headers.get("mcp-session-id")),
        _header_value(result.get("protocolVersion")) if isinstance(result, dict) else None,
    )
    try:
        await _post(server, {"jsonrpc": "2.0", "method": "notifications/initialized"}, session)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in _REFUSED_LOGIN:
            raise
        logger.warning("External MCP server '%s': notifications/initialized: %s", server.name, failure_summary(exc))
    except _DROPPED as exc:
        logger.warning("External MCP server '%s': notifications/initialized: %s", server.name, failure_summary(exc))
    return session


async def _open_session(server: ExternalMcpServer) -> None:
    """The handshake when connecting. Anything that says a plain JSON-RPC server, with no session
    to open, leaves tools/list to decide. A refused login is a refusal: it would refuse that too."""
    async with server._session_lock:
        try:
            _hold(server, await _initialize(server))
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in _REFUSED_LOGIN:
                raise
        except (ValueError, RecursionError, *_DROPPED) as exc:  # ValueError: an answer that isn't JSON, or too much of one
            logger.info("External MCP server '%s': no session: %s", server.name, failure_summary(exc))


def _say_reopen_failed(server: ExternalMcpServer) -> None:
    """A failed rediscovery's error stands until a rediscovery works, so this doesn't replace it."""
    if server.status != ExternalMcpServerStatus.ERROR:
        server.status = ExternalMcpServerStatus.ERROR
        server.last_error = _REOPEN_FAILED


def _clear_failed_reopen(server: ExternalMcpServer) -> None:
    """Only what a failed reopen said: the session it was about is working now."""
    if server.last_error == _REOPEN_FAILED:
        server.status = ExternalMcpServerStatus.CONNECTED
        server.last_error = None


async def _reopen(server: ExternalMcpServer, sent: _Session) -> None:
    """A new session in place of the one this request sent, unless another call has already replaced it.

    A call that waited here while a reopen failed shares what the server said rather than asking again.
    One that gets here later tries again: it is what lets a server that has come back recover. The
    handshake's limit is a little under the tool's, so a server that doesn't answer it fails here like
    one that refuses. A caller's cancel, which is how the tool's own time limit arrives, isn't the
    server's answer, so it records nothing and the next call waiting asks for itself.
    """
    failure_before = server._failed_reopen
    async with server._session_lock:
        if _held(server) != sent:
            return
        if server._failed_reopen is not failure_before:
            raise server._failed_reopen
        try:
            session = await asyncio.wait_for(_initialize(server), settings.mcp_external_timeout_seconds * _REOPEN_SHARE)
        except Exception as exc:
            _say_reopen_failed(server)
            server._failed_reopen = exc
            logger.warning("External MCP server '%s': reopening its session: %s", server.name, failure_summary(exc))
            raise
        _hold(server, session)
        _clear_failed_reopen(server)


async def _refuses_a_ping(server: ExternalMcpServer, session: _Session) -> bool:
    """Whether a ping in this session is refused with a 400 or 404. A ping runs nothing, whatever becomes of it.

    Only the status counts, so no body is read and none can stall this. A ping that fails or runs out
    of its short limit is False, like any other status: nobody knows, so nothing should be sent again.
    """
    limit = min(_MAX_PING_SECONDS, settings.mcp_external_timeout_seconds * _PING_SHARE)
    ping = {"jsonrpc": "2.0", "id": next(_request_ids), "method": "ping"}

    async def status() -> int:
        client = await _client_for(server, limit)
        async with client, client.stream("POST", server.url, json=ping, headers=_headers(server, session)) as response:
            return response.status_code

    try:
        return await asyncio.wait_for(status(), limit) in _SESSION_GONE
    except Exception as exc:
        logger.warning("External MCP server '%s': a ping after a 400: %s", server.name, failure_summary(exc))
        return False


async def _session_is_gone(server: ExternalMcpServer, sent: _Session, method: str, exc: httpx.HTTPStatusError) -> bool:
    """Whether this answer, to what this request sent, means the session has to be opened again.

    The MCP SDK's server answers 404 to an id it doesn't know. A 400 says nothing about the session
    by itself, and nothing about whether a tool ran, since a server can do the work and then answer
    400. So only a request that runs nothing, tools/list, is sent again on one alone, and a tool's
    asks with a ping (``_refuses_a_ping``), in the session it went out in.
    """
    status = exc.response.status_code
    if status == 404:
        return sent.id is not None
    if status != 400 or (sent.id is None and not server._gave_a_session):
        return False
    if method == "tools/list":
        return True
    if not await _refuses_a_ping(server, sent):
        return False
    logger.warning(
        "External MCP server '%s': a tool call answered 400 and its session refused a ping, so a new session is opened and the call sent again",
        server.name,
    )
    return True


async def _request(server: ExternalMcpServer, method: str, params: dict[str, Any] | None = None) -> Any:
    """One request in the server's session. One the server says has gone is opened again, and the request tried once more."""
    message: dict[str, Any] = {"jsonrpc": "2.0", "id": next(_request_ids), "method": method}
    if params is not None:
        message["params"] = params
    sent = _held(server)
    try:
        answer = (await _post(server, message, sent))[0]
    except httpx.HTTPStatusError as exc:
        if not await _session_is_gone(server, sent, method, exc):
            raise
        await _reopen(server, sent)
        answer = (await _post(server, {**message, "id": next(_request_ids)}, _held(server)))[0]
    _clear_failed_reopen(server)
    return answer


def _description(schema: McpToolSchema) -> str:
    """What AgentTool will hold: the MCP spec sets no length, and a short description is a fine one."""
    text = schema.description or ""
    return text[:_MAX_DESCRIPTION] if len(text) >= _MIN_DESCRIPTION else f"External tool: {schema.name}"


def _build_tool(server: ExternalMcpServer, entry: object) -> tuple[McpToolSchema, AgentTool]:
    """A tools/list entry as a schema and a tool. Raises when it can't be one."""
    schema = McpToolSchema.model_validate(entry)
    if len(schema.input_schema.get("properties", {})) > MAX_TOOL_ARGUMENTS:
        raise _TooManyToolsError("too many arguments")
    description = _description(schema)
    return schema, AgentTool(
        name=schema.name,
        description=description,
        input_schema=_create_dynamic_input_model(schema.name, schema.input_schema),
        output_schema=_create_dynamic_output_model(schema.name),
        handler=_create_proxy_handler(server, schema.name, read_only=schema.read_only),
        when_to_use=f"External tool from {server.name}: {description}",
        version=schema.version,
        tags=["external", server.name],
        # The tool's own limit is on its call (_call_within_limit): this one leaves the gate its time too
        timeout_seconds=min(300.0, settings.mcp_external_timeout_seconds + _GATE_SECONDS),
        side_effects=ToolSideEffect.READ if schema.read_only else ToolSideEffect.WRITE,
    )


def _build_tools(server: ExternalMcpServer, entries: list[Any]) -> tuple[list[McpToolSchema], list[AgentTool]]:
    """One tool that can't be built doesn't cost the server its others."""
    if not isinstance(entries, list):
        raise _BadAnswerError("the tools aren't a list")
    if len(entries) > MAX_TOOLS:
        raise _TooManyToolsError("too many tools")
    schemas: list[McpToolSchema] = []
    tools: list[AgentTool] = []
    for position, entry in enumerate(entries):
        try:
            schema, tool = _build_tool(server, entry)
        except Exception as exc:
            logger.warning(
                "External MCP server '%s': skipped tool number %d: %s", server.name, position + 1, failure_summary(exc),
            )
            continue
        schemas.append(schema)
        tools.append(tool)
    return schemas, tools


def _without_name_clashes(
    server: ExternalMcpServer, schemas: list[McpToolSchema], tools: list[AgentTool],
) -> tuple[list[McpToolSchema], list[AgentTool]]:
    """The tools whose MCP name no other tool of this tenant has: one that clashes doesn't cost the server its others."""
    clashes = capability_registry.mcp_name_conflicts(_agent_id(server.name), tools, tenant_id=server.tenant_id)
    for tool, why in clashes:
        logger.warning("External MCP server '%s': skipped tool '%s': %s", server.name, tool.name, why)
    skipped = {id(tool) for tool, _ in clashes}
    kept = [(schema, tool) for schema, tool in zip(schemas, tools) if id(tool) not in skipped]
    return [schema for schema, _ in kept], [tool for _, tool in kept]


class ExternalAgentConnector:
    """Manages connections to external MCP servers."""

    def __init__(self) -> None:
        self._servers: dict[tuple[str, str], ExternalMcpServer] = {}

    async def connect(self, server: ExternalMcpServer) -> list[McpToolSchema]:
        """Connect to external MCP server and discover tools.

        Returns list of discovered tool schemas.
        Raises on connection failure (caller handles).
        """
        key = (server.tenant_id, server.name)
        try:
            await _open_session(server)
            body = await _request(server, "tools/list")
            if "error" in body and body["error"] is not None:
                raise RuntimeError("The server's tools/list answered with an error")
            discovered, agent_tools = _build_tools(server, body.get("result", {}).get("tools", []))
            discovered, agent_tools = _without_name_clashes(server, discovered, agent_tools)
            capability_registry.register_tools(_agent_id(server.name), agent_tools, tenant_id=server.tenant_id)
        except Exception as e:
            # A first try that failed holds nothing, not even the name: an operator's server stays
            # listed with its failure, as does one that has already connected.
            if server.operator_configured or key in self._servers:
                server.status = ExternalMcpServerStatus.ERROR
                server.last_error = _CONNECT_FAILED
                self._servers[key] = server
            logger.error(
                "Failed to connect to external MCP server '%s': %s",
                server.name, failure_summary(e),
            )
            raise

        # What a person approves of a call to it runs through the action gate's handler (_run_approved_call)
        register_executor(_agent_id(server.name), run_action, name=f"MCP server {server.name}")
        server.status = ExternalMcpServerStatus.CONNECTED
        server.tools_discovered = len(discovered)
        server.last_connected_at = datetime.now(timezone.utc)
        server.last_error = None
        self._servers[key] = server

        logger.info(
            "Connected to external MCP server '%s' — discovered %d tools: %s",
            server.name, len(discovered), [t.name for t in discovered],
        )
        return discovered

    async def disconnect(self, server_name: str, tenant_id: str) -> None:
        """Disconnect this tenant's external MCP server and unregister its tools."""
        capability_registry.unregister_tools(_agent_id(server_name), tenant_id=tenant_id)
        server = self._servers.pop((tenant_id, server_name), None)
        if server:
            server.status = ExternalMcpServerStatus.DISCONNECTED
        logger.info("Disconnected from external MCP server '%s'", server_name)

    async def rediscover(self, server_name: str, tenant_id: str) -> list[McpToolSchema]:
        """Re-discover tools from this tenant's already connected server.

        Detects version changes, schema changes, and removed tools.
        """
        server = self._servers.get((tenant_id, server_name))
        if not server:
            raise ValueError(f"Server '{server_name}' not registered")

        old_tools = capability_registry.get_tools(_agent_id(server_name), tenant_id=tenant_id)
        old_schemas = {t.name: t.to_mcp_schema() for t in old_tools}

        new_schemas = await self.connect(server)

        # Detect schema and version changes
        for schema in new_schemas:
            old_tool_schema = old_schemas.get(schema.name)
            if old_tool_schema is not None:
                old_version = old_tool_schema.get("version", "1.0.0")
                new_version = schema.version

                if old_version != new_version:
                    logger.warning(
                        "Version change for external tool '%s' on server '%s': "
                        "%s -> %s",
                        schema.name, server_name, old_version, new_version,
                    )

                # Compare structural schema changes (property names + required)
                # Avoids false positives from Pydantic metadata (title, etc.)
                old_input = old_tool_schema.get("inputSchema", {})
                new_input = schema.input_schema
                old_props = set(old_input.get("properties", {}).keys())
                new_props = set(new_input.get("properties", {}).keys())
                old_required = set(old_input.get("required", []))
                new_required = set(new_input.get("required", []))

                if old_props != new_props or old_required != new_required:
                    logger.warning(
                        "Schema change for external tool '%s' on server '%s': "
                        "inputSchema changed (version: %s -> %s). "
                        "Old properties: %s, New properties: %s",
                        schema.name, server_name,
                        old_version, new_version,
                        sorted(old_props),
                        sorted(new_props),
                    )

        # Detect removed tools
        new_tool_names = {s.name for s in new_schemas}
        for old_name in old_schemas:
            if old_name not in new_tool_names:
                logger.warning(
                    "Tool '%s' removed from external server '%s'",
                    old_name, server_name,
                )

        return new_schemas

    def list_servers(self, tenant_id: str) -> list[ExternalMcpServer]:
        """Return this tenant's registered external servers."""
        return [s for s in self._servers.values() if s.tenant_id == tenant_id]

    def get_server(self, name: str, tenant_id: str) -> ExternalMcpServer | None:
        """Return this tenant's server with this name."""
        return self._servers.get((tenant_id, name))


async def _call_tool(server: ExternalMcpServer, tool_name: str, args: dict[str, Any]) -> Any:
    """One tools/call to the server: the tool's answer. Raises ToolFailedError with a fixed sentence."""
    try:
        body = await _request(server, "tools/call", {"name": tool_name, "arguments": args})
    except (httpx.HTTPStatusError, ValueError) as exc:  # ValueError: an answer that isn't JSON, or too much of one
        logger.warning("External tool '%s' failed: %s", tool_name, failure_summary(exc))
        raise ToolFailedError(SERVER_ANSWERED_ERROR) from None
    except (httpx.HTTPError, DestinationRefusedError, OSError, asyncio.TimeoutError) as exc:
        logger.warning("External tool '%s' failed: %s", tool_name, failure_summary(exc))
        raise ToolFailedError(COULDNT_REACH) from None

    if not isinstance(body, dict) or body.get("error") is not None:
        logger.warning("External tool '%s' failed: the server's answer held an error", tool_name)
        raise ToolFailedError(SERVER_ANSWERED_ERROR)

    result = body.get("result", {})
    if isinstance(result, dict) and result.get("isError"):
        logger.warning("External tool '%s' failed: the tool said it failed", tool_name)
        raise ToolFailedError(SERVER_ANSWERED_ERROR)

    content = result.get("content", [])
    if content and content[0].get("type") == "text":
        try:
            return json.loads(content[0]["text"])
        except (json.JSONDecodeError, KeyError):
            return content[0].get("text", "")
    return result


def _called(server_name: str, tool_name: str) -> str:
    return f"Called {tool_name} on the MCP server {server_name}"


async def _call_within_limit(server: ExternalMcpServer, tool_name: str, args: dict[str, Any]) -> Any:
    """``_call_tool`` within the tool's own limit, so the gate keeps its time for the row after."""
    try:
        return await asyncio.wait_for(_call_tool(server, tool_name, args), settings.mcp_external_timeout_seconds)
    except asyncio.TimeoutError:
        logger.warning("External tool '%s' failed: no answer within its limit", tool_name)
        raise ToolFailedError(COULDNT_REACH) from None


def _seal(args: dict[str, Any]) -> str | None:
    """The arguments as a request holds them, to run with once approved; None when they're too large."""
    from agenttel_server.platform.secret_box import MCP_CALL_ARGUMENTS, encrypt

    text = json.dumps(args, default=str)
    if len(text.encode("utf-8")) > MAX_HELD_ARGUMENT_BYTES:
        return None
    return encrypt(MCP_CALL_ARGUMENTS, text)


def _unseal(sealed: object) -> dict[str, Any] | None:
    from agenttel_server.platform.secret_box import MCP_CALL_ARGUMENTS, InvalidToken, decrypt

    if not isinstance(sealed, str):
        return None
    try:
        args = json.loads(decrypt(MCP_CALL_ARGUMENTS, sealed))
    except (InvalidToken, ValueError):
        return None
    return args if isinstance(args, dict) else None


async def _too_large_row(server: ExternalMcpServer, tool_name: str, params: dict[str, Any], context: ToolCallContext) -> None:
    """The one row of a call whose arguments are too large to hold for a person: nothing ran and nobody was asked."""
    from agenttel_server.platform.audit import audit_logger

    await audit_logger.log_action(
        agent_id=_agent_id(server.name),
        action_type=CALL_EXTERNAL_TOOL,
        description=_called(server.name, tool_name).replace("Called", "Call", 1),
        input_data=params,
        status="failed",
        person=context.person or None,
        outcome_detail=ARGUMENTS_TOO_LARGE,
    )


async def _gated_call(
    server: ExternalMcpServer, tool_name: str, args: dict[str, Any], context: ToolCallContext, *, read_only: bool = False,
) -> Any:
    """A call through the action gate (platform/actions.py), as the module says: a read-only tool's as auto-approve
    on a server whose hints an admin trusts, any other's under the server's policy. Only a person over POST /mcp
    calls one (agents/capabilities.py). The audit log has its one row, the person's who called it."""
    if context.caller_agent_id != MCP_CALLER:
        raise ToolFailedError(NOT_FOR_AGENTS)  # the registry refuses it first; this holds if anything else asks
    answers: list[Any] = []
    chosen = await server_settings(server)
    policy = AgentPolicy.AUTO_APPROVE.value if read_only and chosen.trust_read_only_hints else chosen.policy

    async def call_now(_params: dict, _context: ToolCallContext, _service: str) -> dict:
        try:
            answers.append(await _call_within_limit(server, tool_name, args))
        except ToolFailedError as exc:
            return {"success": False, "message": str(exc)}
        return {"success": True, "message": _called(server.name, tool_name)}

    params: dict[str, Any] = {
        "server": server.name, "tool": tool_name, "server_ref": server_ref(server),
        "arguments": stored(args, MAX_STORED_ARGUMENT_BYTES),
        "asked_by": context.person,  # who may read the answer an approved run keeps (api/audit.py)
    }
    if policy == AgentPolicy.REQUIRE_APPROVAL.value:
        sealed = _seal(args)
        if sealed is None:
            await _too_large_row(server, tool_name, params, context)
            raise ToolFailedError(ARGUMENTS_TOO_LARGE)
        params[SEALED_PARAM] = sealed
    outcome = await execute_or_propose(
        CALL_EXTERNAL_TOOL, _agent_id(server.name), params,
        _called(server.name, tool_name).replace("Called", "Call", 1), "medium", context, handler=call_now, policy=policy,
    )
    message = action_message(outcome, AWAITING_APPROVAL)  # raises ToolFailedError when the call failed
    if outcome.get("executed"):
        return answers[0] if answers else {}
    return {"executed": False, "message": message, "action_id": outcome.get("action_id", "")}


@gate_only
async def _run_approved_call(params: dict, context: ToolCallContext, _service: str) -> dict:
    """A call a person approved: to the server of that name the tenant has connected now, if it's still at the URL
    it was asked about and still offers the tool. Its answer, redacted and capped, is kept on this run's row, for
    whoever asked to read."""
    name, tool_name = str(params.get("server", "")), str(params.get("tool", ""))
    server = external_agent_connector.get_server(name, context.tenant_id)
    if server is None or server.status != ExternalMcpServerStatus.CONNECTED:
        return {"success": False, "message": NOT_CONNECTED}
    if params.get("server_ref") != server_ref(server):
        return {"success": False, "message": SERVER_MOVED}
    if tool_name not in {t.name for t in capability_registry.get_tools(_agent_id(name), tenant_id=context.tenant_id)}:
        return {"success": False, "message": TOOL_GONE}
    arguments = _unseal(params.get(SEALED_PARAM))
    if arguments is None:
        return {"success": False, "message": ARGUMENTS_UNREADABLE}
    try:
        answer = await _call_within_limit(server, tool_name, arguments)
    except ToolFailedError as exc:
        return {"success": False, "message": str(exc)}
    return {
        "success": True, "message": _called(name, tool_name),
        "details": {"answer": stored(answer, MAX_STORED_ANSWER_BYTES)},
    }


def _create_proxy_handler(server: ExternalMcpServer, tool_name: str, *, read_only: bool = False) -> Any:
    """Create an async handler that proxies tool calls to external MCP server, through the action gate."""

    async def proxy_handler(
        validated_input: Any, context: ToolCallContext,
    ) -> Any:
        """Proxy tool call to external MCP server via JSON-RPC."""
        if hasattr(validated_input, "model_dump"):
            args = validated_input.model_dump()
        else:
            args = dict(validated_input) if validated_input else {}
        return await _gated_call(server, tool_name, args, context, read_only=read_only)

    return proxy_handler


def _create_dynamic_input_model(
    tool_name: str, json_schema: dict[str, Any],
) -> type:
    """Create a Pydantic model from JSON Schema for external tool input.

    MVP: maps JSON Schema types to Python types. Falls back to permissive
    model for unknown schemas.
    """
    from pydantic import BaseModel, Field

    properties = json_schema.get("properties", {})
    required = set(json_schema.get("required", []))

    if not properties:
        model = type(
            f"External_{tool_name}_Input",
            (BaseModel,),
            {"__annotations__": {}, "model_config": {"extra": "allow"}},
        )
        return model

    _type_map = {
        "string": str,
        "integer": int,
        "number": float,
        "boolean": bool,
        "array": list,
        "object": dict,
    }

    annotations: dict[str, Any] = {}
    field_defs: dict[str, Any] = {}
    for prop_name, prop_schema in properties.items():
        prop_type = prop_schema.get("type", "string")
        python_type = _type_map.get(prop_type, Any)

        if prop_name in required:
            annotations[prop_name] = python_type
            field_defs[prop_name] = Field(...)
        else:
            annotations[prop_name] = Optional[python_type]  # noqa: UP045 — runtime expression, not annotation
            field_defs[prop_name] = Field(default=None)

    namespace: dict[str, Any] = {"__annotations__": annotations, **field_defs}
    model = type(f"External_{tool_name}_Input", (BaseModel,), namespace)
    return model


def _create_dynamic_output_model(tool_name: str) -> type:
    """Create a permissive output model for external tool results."""
    from pydantic import BaseModel

    return type(
        f"External_{tool_name}_Output",
        (BaseModel,),
        {"__annotations__": {}, "model_config": {"extra": "allow"}},
    )


# Singleton
external_agent_connector = ExternalAgentConnector()

# A call a person approved runs through the gate's handler for its type (platform/actions.py run_action)
register_action_handler(CALL_EXTERNAL_TOOL, _run_approved_call, needs=("server", "tool"))
