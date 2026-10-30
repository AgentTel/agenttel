"""MCP JSON-RPC 2.0 handler.

Exposes capability_registry tools over the MCP protocol.
Thin layer -- all tool logic lives in capability_registry.

JSON-RPC 2.0 methods:
  tools/list   -> returns all tools with MCP schemas
  tools/call   -> validates input, invokes tool, returns result

A tool that may change something needs an operator or admin (``can_write``): a write tool
goes straight to its handler, and some are auto-approved by policy. An external server's
tools say nothing about what they change, so they count as writes. They also belong to the
tenant that registered the server: for anyone else they aren't there.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from agenttel_server.agents.capabilities import capability_registry
from agenttel_server.mcp.external_agent import external_agent_connector
from agenttel_server.models.capabilities import ToolCallContext

logger = logging.getLogger(__name__)


class McpJsonRpcHandler:
    """Handles JSON-RPC 2.0 requests for MCP protocol."""

    async def handle(self, body: dict[str, Any], tenant_id: str, can_write: bool = False) -> dict[str, Any]:
        """Process a single JSON-RPC 2.0 request.

        Args:
            body: Parsed JSON-RPC request body
            tenant_id: Authenticated tenant (from auth middleware)
            can_write: The caller's role may call tools that change something (default: it may not)

        Returns:
            JSON-RPC 2.0 response dict (always includes jsonrpc, id)
        """
        if body.get("jsonrpc") != "2.0":
            return _jsonrpc_error(
                body.get("id"), -32600, "Invalid Request: missing jsonrpc 2.0",
            )

        method = body.get("method")
        params = body.get("params", {})
        req_id = body.get("id")

        if method == "tools/list":
            return self._handle_tools_list(req_id, tenant_id)

        if method == "tools/call":
            return await self._handle_tools_call(req_id, params, tenant_id, can_write)

        return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")

    def _handle_tools_list(
        self, req_id: Any, tenant_id: str,
    ) -> dict[str, Any]:
        """Return the tools this tenant can call, with MCP schemas."""
        tool_schemas = [
            t.to_mcp_schema()
            for agent_id, tools in capability_registry._tools.items()
            if not _other_tenants_server(agent_id, tenant_id)
            for t in tools
        ]
        return _jsonrpc_result(req_id, {"tools": tool_schemas})

    async def _handle_tools_call(
        self, req_id: Any, params: dict[str, Any], tenant_id: str, can_write: bool,
    ) -> dict[str, Any]:
        """Call a tool by name via capability_registry.

        Expected params:
            name: str -- tool name ("agent_id/tool_name" or just "tool_name")
            arguments: dict -- tool input params
        """
        tool_name = params.get("name")
        tool_args = params.get("arguments", {})

        if not tool_name:
            return _jsonrpc_error(
                req_id, -32602, "Invalid params: 'name' is required",
            )

        agent_id, resolved_name = _resolve_tool_name(tool_name, tenant_id)

        if agent_id is None or _other_tenants_server(agent_id, tenant_id):
            return _jsonrpc_error(req_id, -32601, f"Tool not found: {tool_name}")

        if not can_write and not _only_reads(agent_id, resolved_name):
            return _jsonrpc_error(req_id, -32000, "Requires role: operator, admin")

        context = ToolCallContext(
            tenant_id=tenant_id,
            caller_agent_id="mcp",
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


def _other_tenants_server(agent_id: str, tenant_id: str) -> bool:
    """Whether these are an external server's tools, and another tenant registered it."""
    if not agent_id.startswith("external:"):
        return False
    server = external_agent_connector.get_server(agent_id.removeprefix("external:"))
    return server is not None and server.tenant_id != tenant_id


def _only_reads(agent_id: str, tool_name: str) -> bool:
    """Whether this tool changes nothing. An unknown tool passes: calling it answers not found."""
    if agent_id.startswith("external:"):
        return False
    tool = next((t for t in capability_registry.get_tools(agent_id) if t.name == tool_name), None)
    return tool is None or tool.is_read_only()


def _resolve_tool_name(tool_name: str, tenant_id: str) -> tuple[Any, str]:
    """Resolve a tool name to (agent_id, tool_name).

    Supports two formats:
    - "agent_id/tool_name" -> direct lookup
    - "tool_name" -> scan all agents, return first match
    """
    if "/" in tool_name:
        parts = tool_name.split("/", 1)
        return parts[0], parts[1]

    # Scan all agents for this tool name
    for agent_id, tools in capability_registry._tools.items():
        if _other_tenants_server(agent_id, tenant_id):
            continue
        for t in tools:
            if t.name == tool_name:
                return agent_id, tool_name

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
