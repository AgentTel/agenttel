"""MCP JSON-RPC 2.0 handler.

Exposes capability_registry tools over the MCP protocol.
Thin layer -- all tool logic lives in capability_registry.

JSON-RPC 2.0 methods:
  initialize   -> the protocol version this server speaks, its capabilities and its name
  ping         -> an empty result
  notifications/* (no id) -> nothing: the router answers 202 with no body
  tools/list   -> returns all tools with MCP schemas
  tools/call   -> validates input, invokes tool, returns result

A tool's name here is its agent's namespace and its own (``models/capabilities.py`` ``mcp_tool_name``), unique
in the list, with its annotations from its side effects (``AgentTool.mcp_annotations``). tools/call takes:

    "error_budget_get_budget_status" ───▶ the name tools/list gives
    "error-budget-agent/get_budget_status" ▶ agent id and tool, as before
    "get_budget_status" ────────────────▶ not found: a tool's own name alone could be two tools

A client needs no role for the handshake, and there is no session: every request stands on its
login alone, so a client that skips the handshake works too.

A viewer may call only what the read list names (``plugins.viewer_tools()``): a tool's READ
tag is its default, and says nothing about spending LLM tokens, so a tool nobody listed
fails closed. Anything else needs an operator or admin (``can_write``). An external server's
tools belong to the tenant that registered it: for anyone else they aren't there.

Arguments go through the app's odd-input check before a tool runs. A tool that fails says a
fixed sentence, as ``capability_registry.call_tool`` answers; its exception's text stays in the log.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from agenttel_server import __version__
from agenttel_server.agents.capabilities import capability_registry
from agenttel_server.api.odd_input import INVALID_INPUT_MESSAGE, holds_odd_value
from agenttel_server.models.capabilities import MCP_CALLER, ToolCallContext
from agenttel_server.plugins import viewer_tools

logger = logging.getLogger(__name__)

# Those whose transport this is (Streamable HTTP), latest first. 2024-11-05 used another one.
PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26")


class McpJsonRpcHandler:
    """Handles JSON-RPC 2.0 requests for MCP protocol."""

    async def handle(
        self, body: Any, tenant_id: str, can_write: bool = False, person: str = "",
    ) -> dict[str, Any] | None:
        """Process a single JSON-RPC 2.0 request.

        Args:
            body: Parsed JSON-RPC request body: a request is an object, and batches aren't supported
            tenant_id: Authenticated tenant (from auth middleware)
            can_write: The caller's role may call any tool (default: only the read list)
            person: The signed-in caller's name, for what a tool records as who did it

        Returns:
            JSON-RPC 2.0 response dict (always includes jsonrpc, id), or None for a
            notification, which gets no response
        """
        if not isinstance(body, dict):
            return _jsonrpc_error(None, -32600, "Invalid Request: expected a JSON object")

        if body.get("jsonrpc") != "2.0":
            return _jsonrpc_error(
                body.get("id"), -32600, "Invalid Request: missing jsonrpc 2.0",
            )

        method = body.get("method")
        params = body.get("params", {})
        req_id = body.get("id")

        if isinstance(method, str) and method.startswith("notifications/") and "id" not in body:
            return None

        if method == "initialize":
            return self._handle_initialize(req_id, params)

        if method == "ping":
            return _jsonrpc_result(req_id, {})

        if method == "tools/list":
            return self._handle_tools_list(req_id, tenant_id)

        if method == "tools/call":
            return await self._handle_tools_call(req_id, params, tenant_id, can_write, person)

        return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")

    def _handle_initialize(self, req_id: Any, params: Any) -> dict[str, Any]:
        """The version asked for when this server speaks it, or else its latest: the client decides whether to go on."""
        if not isinstance(params, dict):
            return _jsonrpc_error(req_id, -32602, "Invalid params: expected an object")
        asked = params.get("protocolVersion")
        return _jsonrpc_result(req_id, {
            "protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "agenttel", "version": __version__},
        })

    def _handle_tools_list(
        self, req_id: Any, tenant_id: str,
    ) -> dict[str, Any]:
        """Return the tools this tenant can call, with MCP schemas: each by its namespaced name, with its annotations."""
        tool_schemas = [
            tool.to_mcp_schema(agent_id)
            for agent_id, tool in capability_registry.mcp_tools(tenant_id).values()
        ]
        return _jsonrpc_result(req_id, {"tools": tool_schemas})

    async def _handle_tools_call(
        self, req_id: Any, params: dict[str, Any], tenant_id: str, can_write: bool, person: str,
    ) -> dict[str, Any]:
        """Call a tool by name via capability_registry.

        Expected params:
            name: str -- the tool's MCP name, or "agent_id/tool_name"
            arguments: dict -- tool input params
        """
        if not isinstance(params, dict):
            return _jsonrpc_error(req_id, -32602, "Invalid params: expected an object")

        tool_name = params.get("name")
        tool_args = params.get("arguments", {})

        if not tool_name or not isinstance(tool_name, str):
            return _jsonrpc_error(
                req_id, -32602, "Invalid params: 'name' is required",
            )

        if not isinstance(tool_args, dict):
            return _jsonrpc_error(req_id, -32602, "Invalid params: 'arguments' must be an object")

        if holds_odd_value(tool_args):
            return _jsonrpc_error(req_id, -32602, INVALID_INPUT_MESSAGE)

        agent_id, resolved_name = _resolve_tool_name(tool_name, tenant_id)

        # Another tenant's tool and one that doesn't exist get the same answer.
        if agent_id is None or capability_registry.get_tool(agent_id, resolved_name, tenant_id) is None:
            return _jsonrpc_error(req_id, -32601, f"Tool not found: {tool_name}")

        if not can_write and (agent_id, resolved_name) not in viewer_tools():
            return _jsonrpc_error(req_id, -32000, "Requires role: operator, admin")

        context = ToolCallContext(
            tenant_id=tenant_id,
            caller_agent_id=MCP_CALLER,
            person=person,
            correlation_id=str(req_id) if req_id else "",
        )

        result = await capability_registry.call_tool(
            agent_id=agent_id,
            tool_name=resolved_name,
            params=tool_args,
            context=context,
        )

        if not result.success:
            error_msg = result.error.message if result.error else "Unknown error"
            return _jsonrpc_error(req_id, -32000, error_msg)

        # MCP response format: content array with text items
        content: list[dict[str, Any]] = []
        if result.data is not None:
            try:
                if hasattr(result.data, "model_dump"):
                    text = json.dumps(result.data.model_dump(), default=str)
                else:
                    text = json.dumps(result.data, default=str)
            except (TypeError, ValueError):
                text = str(result.data)
            content.append({"type": "text", "text": text})

        return _jsonrpc_result(req_id, {"content": content, "isError": False})


def _resolve_tool_name(tool_name: str, tenant_id: str) -> tuple[Any, str]:
    """Resolve a tool name to (agent_id, tool_name).

    Supports two formats, and nothing else: a tool's own name alone could be two agents' tools.
    - the MCP name tools/list gives ("slo_get_budget_status") -> that tool
    - "agent_id/tool_name" -> direct lookup
    """
    named = capability_registry.mcp_tools(tenant_id).get(tool_name)
    if named is not None:
        agent_id, tool = named
        return agent_id, tool.name

    if "/" in tool_name:
        parts = tool_name.split("/", 1)
        return parts[0], parts[1]

    return None, tool_name


def _jsonrpc_result(req_id: Any, result: Any) -> dict[str, Any]:
    """Build a JSON-RPC 2.0 success response."""
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    """Build a JSON-RPC 2.0 error response."""
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": code, "message": message},
    }
