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
   built is skipped with a warning, and a description too short for AgentTool gets the fallback text
4. Proxy handler checks again and makes tools/call to external server on invocation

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
                 a 400 whose own text says the session or initialization is the problem, to one that
                 sent a session or from a server that has given one ──▶ the same
                 any other 400 ──▶ a failed call. A server can run a tool and then answer 400, so
                 it isn't sent again, and the session and the listing stay as they were
                 tools/list runs nothing, so it gets the reopen and the retry on any such 400
    a reopen ──▶ one at a time per server, and the calls that waited share what the server said
                 what is held stays until a new initialize has answered, so a failed reopen costs
                 those calls and says so in status and last_error, unless a failed rediscovery
                 already does. The next call tries again, and the next request that works clears it
                 a caller's cancel or time limit says nothing about the server, so it changes none
                 of that, and the next call waiting runs its own initialize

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
import itertools
import json
import logging
import re
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from typing import Any, NamedTuple, Optional

import httpx

from agenttel_server import __version__
from agenttel_server.agents.capabilities import capability_registry
from agenttel_server.config import settings
from agenttel_server.mcp.models import ExternalMcpServer, ExternalMcpServerStatus, McpToolSchema
from agenttel_server.models.capabilities import (
    EXTERNAL_AGENT_PREFIX,
    AgentTool,
    ToolCallContext,
    ToolFailedError,
    ToolSideEffect,
)
from agenttel_server.platform.destinations import (
    MCP_ALLOWLIST,
    DestinationRefusedError,
    check_url,
    delivery_client,
)

logger = logging.getLogger(__name__)

# The exception's own text can hold the URL, its token or an internal address: it goes to
# the log, and the listing says this.
_CONNECT_FAILED = "Couldn't connect to the server or read its tools"
_REOPEN_FAILED = "The server's session ended and a new one couldn't be opened"
SERVER_ANSWERED_ERROR = "The server answered with an error"
COULDNT_REACH = "Couldn't reach the server"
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
# What a server says when it is the session or the handshake it refused: the MCP SDK's server and the
# handlers its examples show, in full. The whole text has to be one of these, because a tool's own error
# can mention a session, and a request sent again on the strength of that could run the tool twice.
_SESSION_REFUSAL = re.compile(
    r"(?:bad request:\s*)?(?:"
    r"server not initialized"
    r"|mcp-session-id header is required"
    r"|no valid session(?: id)?(?: provided)?"
    r"|missing session(?: id)?"
    r"|invalid(?: or expired)? session(?: id)?"
    r"|session not found"
    r")\.?",
    re.IGNORECASE,
)
# Such a sentence is short. Past this the answer isn't one, and the rest isn't read.
_MAX_REFUSAL_BYTES = 4096
# Each request of a session needs an id of its own.
_request_ids = itertools.count(1)


class _BadAnswerError(ValueError):
    """An answer this client won't read: too large, compressed, or a stream that ended without the answer."""


class _TooManyToolsError(ValueError):
    """A server offering more tools than ``MAX_TOOLS``."""


class _SessionRefusedError(httpx.HTTPStatusError):
    """A 400 whose own text says the session or initialization is the problem."""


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


def _error_texts(body: bytes) -> list[str]:
    """Where a 400's body holds its error: a JSON-RPC error's message, one of the usual fields, or the whole of a plain text."""
    try:
        parsed = json.loads(body)
    except (ValueError, RecursionError):
        return [body.decode("utf-8", "replace").strip()]
    if not isinstance(parsed, dict):
        return []
    error = parsed.get("error")
    candidates = [error.get("message") if isinstance(error, dict) else error, parsed.get("message"), parsed.get("detail")]
    return [text.strip() for text in candidates if isinstance(text, str)]


async def _refuses_the_session(response: httpx.Response) -> bool:
    """Whether this 400 says so itself. An answer that can't be read to its end here says nothing."""
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        return False
    body = b""
    try:
        async for chunk in response.aiter_bytes():
            body += chunk
            if len(body) > _MAX_REFUSAL_BYTES:
                return False
    except httpx.HTTPError:
        return False
    return any(_SESSION_REFUSAL.fullmatch(text) for text in _error_texts(body))


async def _post(server: ExternalMcpServer, message: dict[str, Any], session: _Session) -> tuple[Any, httpx.Headers]:
    """One JSON-RPC message to a server, in this session: its parsed answer, or None for a notification, and the answer's headers.

    A tenant's server: the destination is checked, the connection pinned to a checked address.
    An operator's: neither. A redirect is an answer for both, and ``raise_for_status`` refuses it.
    ``asyncio.TimeoutError`` past the time limit, which a server sending steadily never trips on httpx's own.
    """
    timeout = settings.mcp_external_timeout_seconds

    async def exchange() -> tuple[Any, httpx.Headers]:
        if server.operator_configured:
            client = httpx.AsyncClient(timeout=timeout, follow_redirects=False)
        else:
            await check_url(server.url, MCP_ALLOWLIST)
            client = delivery_client(timeout, MCP_ALLOWLIST)
        async with client, client.stream("POST", server.url, json=message, headers=_headers(server, session)) as response:
            if response.status_code == 400 and await _refuses_the_session(response):
                raise _SessionRefusedError("the session was refused", request=response.request, response=response)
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
    One that gets here later tries again: it is what lets a server that has come back recover. A
    caller's cancel, which is how the tool's own time limit arrives, isn't the server's answer, so it
    records nothing and the next call waiting asks for itself.
    """
    failure_before = server._failed_reopen
    async with server._session_lock:
        if _held(server) != sent:
            return
        if server._failed_reopen is not failure_before:
            raise server._failed_reopen
        try:
            session = await _initialize(server)
        except Exception as exc:
            _say_reopen_failed(server)
            server._failed_reopen = exc
            logger.warning("External MCP server '%s': reopening its session: %s", server.name, failure_summary(exc))
            raise
        _hold(server, session)
        _clear_failed_reopen(server)


def _session_is_gone(server: ExternalMcpServer, sent: _Session, method: str, exc: httpx.HTTPStatusError) -> bool:
    """Whether this answer, to what this request sent, means the session has to be opened again.

    The MCP SDK's server answers 404 to an id it doesn't know, and a transport it has only just built
    answers 400 with "Server not initialized", as the handlers its examples show do with "No valid
    session". Any other 400 says nothing about the session. It says nothing about whether a tool ran
    either, since a server can do the work and then answer 400. So only a request that runs nothing,
    tools/list, is sent again on one, and a tool's stays a failed call that leaves the session alone.
    """
    status = exc.response.status_code
    if status == 404:
        return sent.id is not None
    if status != 400 or (sent.id is None and not server._gave_a_session):
        return False
    return method == "tools/list" or isinstance(exc, _SessionRefusedError)


async def _request(server: ExternalMcpServer, method: str, params: dict[str, Any] | None = None) -> Any:
    """One request in the server's session. One the server says has gone is opened again, and the request tried once more."""
    message: dict[str, Any] = {"jsonrpc": "2.0", "id": next(_request_ids), "method": method}
    if params is not None:
        message["params"] = params
    sent = _held(server)
    try:
        answer = (await _post(server, message, sent))[0]
    except httpx.HTTPStatusError as exc:
        if not _session_is_gone(server, sent, method, exc):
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
        handler=_create_proxy_handler(server, schema.name),
        when_to_use=f"External tool from {server.name}: {description}",
        version=schema.version,
        tags=["external", server.name],
        timeout_seconds=settings.mcp_external_timeout_seconds,
        side_effects=ToolSideEffect.WRITE,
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


def _create_proxy_handler(server: ExternalMcpServer, tool_name: str) -> Any:
    """Create an async handler that proxies tool calls to external MCP server."""

    async def proxy_handler(
        validated_input: Any, context: ToolCallContext,
    ) -> Any:
        """Proxy tool call to external MCP server via JSON-RPC."""
        if hasattr(validated_input, "model_dump"):
            args = validated_input.model_dump()
        else:
            args = dict(validated_input) if validated_input else {}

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
