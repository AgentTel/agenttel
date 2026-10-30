"""FastAPI router for MCP protocol endpoints.

POST /mcp        -- JSON-RPC 2.0 handler (tools/list, tools/call)
GET  /mcp/docs   -- Tool documentation (human-readable JSON)
GET  /mcp/health -- Health check
"""

from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import APIRouter, Depends, Request, Response

from agenttel_server.agents.capabilities import capability_registry
from agenttel_server.auth.dependencies import get_current_user
from agenttel_server.auth.models import ROLE_RANK, Role, UserResponse
from agenttel_server.mcp.server import McpJsonRpcHandler, _jsonrpc_error
from agenttel_server.platform.context import get_tenant_id

logger = logging.getLogger(__name__)
router = APIRouter(tags=["mcp"])

_handler = McpJsonRpcHandler()


@router.post("/mcp")
async def mcp_jsonrpc(request: Request, user: UserResponse = Depends(get_current_user)) -> Response:
    """JSON-RPC 2.0 endpoint for MCP protocol.

    Accepts any JSON-RPC method. Currently supports:
    - tools/list: List all available tools with schemas
    - tools/call: Call a tool by name with arguments
    """
    try:
        body = await request.json()
    except (json.JSONDecodeError, Exception):
        return Response(
            content=json.dumps(_jsonrpc_error(None, -32700, "Parse error")),
            media_type="application/json",
            status_code=400,
        )

    # The caller's tenant, set by the auth dependency (main.py mounts this router with it).
    can_write = ROLE_RANK[user.role] >= ROLE_RANK[Role.OPERATOR]
    result = await _handler.handle(body, tenant_id=get_tenant_id(), can_write=can_write)
    return Response(
        content=json.dumps(result, default=str),
        media_type="application/json",
    )


@router.get("/mcp/docs")
async def mcp_docs() -> dict[str, Any]:
    """Comprehensive tool documentation for MCP clients.

    Returns tools grouped by agent with full MCP schemas,
    when_to_use guidance, tags, examples, and call format.
    """
    agents_doc: dict[str, Any] = {}

    for agent_id, tools in capability_registry._tools.items():
        agent_tools = []
        for tool in tools:
            doc = tool.to_mcp_schema()
            doc["when_to_use"] = tool.when_to_use
            doc["tags"] = tool.tags
            doc["examples"] = tool.examples
            doc["timeout_seconds"] = tool.timeout_seconds
            doc["call_format"] = {
                "method": "tools/call",
                "params": {
                    "name": tool.name,
                    "arguments": {
                        prop: f"<{prop_schema.get('type', 'any')}>"
                        for prop, prop_schema in doc.get(
                            "inputSchema", {},
                        ).get("properties", {}).items()
                    },
                },
            }
            agent_tools.append(doc)

        is_external = agent_id.startswith("external:")
        agents_doc[agent_id] = {
            "agent_id": agent_id,
            "is_external": is_external,
            "tool_count": len(agent_tools),
            "tools": agent_tools,
        }

    all_tools = capability_registry.list_all_tools()
    return {
        "data": {
            "protocol": "MCP/JSON-RPC 2.0",
            "total_tools": len(all_tools),
            "total_agents": len(agents_doc),
            "agents": agents_doc,
            "usage": {
                "list_tools": {
                    "method": "POST",
                    "url": "/mcp",
                    "body": {
                        "jsonrpc": "2.0", "id": 1, "method": "tools/list",
                    },
                },
                "call_tool": {
                    "method": "POST",
                    "url": "/mcp",
                    "body": {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": "<tool_name>", "arguments": {}},
                    },
                },
            },
        },
        "error": None,
    }


@router.get("/mcp/health")
async def mcp_health() -> dict[str, Any]:
    """MCP server health check."""
    tools = capability_registry.list_all_tools()
    agents = list(capability_registry._tools.keys())
    return {
        "data": {
            "status": "ok",
            "tools_registered": len(tools),
            "agents_connected": len(agents),
            "protocol": "MCP/JSON-RPC 2.0",
        },
        "error": None,
    }
