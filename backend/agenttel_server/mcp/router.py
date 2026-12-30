"""FastAPI router for MCP protocol endpoints.

POST /mcp        -- JSON-RPC 2.0 handler (initialize, ping, notifications, tools/list, tools/call)
GET  /mcp/docs   -- Tool documentation (human-readable JSON)
GET  /mcp/health -- Health check

All three answer for the caller's tenant: the built-in agents' tools and its own external
servers', never another tenant's, not even a count.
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
from agenttel_server.models.capabilities import EXTERNAL_AGENT_PREFIX
from agenttel_server.platform.context import get_tenant_id

logger = logging.getLogger(__name__)
router = APIRouter(tags=["mcp"])

_handler = McpJsonRpcHandler()


@router.post("/mcp")
async def mcp_jsonrpc(request: Request, user: UserResponse = Depends(get_current_user)) -> Response:
    """JSON-RPC 2.0 endpoint for MCP protocol.

    Accepts any JSON-RPC method. Currently supports:
    - initialize, ping and notifications: the handshake a standard client starts with
    - tools/list: List all available tools with schemas
    - tools/call: Call a tool by name with arguments

    An answer is always one JSON object, which Streamable HTTP allows, and a notification
    gets 202 with no body. There is no GET: this server opens no stream of its own.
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
    result = await _handler.handle(body, tenant_id=get_tenant_id(), can_write=can_write, person=user.username)
    if result is None:
        return Response(status_code=202)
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
    visible = capability_registry.tools_by_agent(get_tenant_id(), external=True)

    for agent_id, tools in visible.items():
        agent_tools = []
        for tool in tools:
            doc = tool.to_mcp_schema(agent_id)
            doc["tool_name"] = tool.name
            doc["when_to_use"] = tool.when_to_use
            doc["tags"] = tool.tags
            doc["examples"] = tool.examples
            doc["timeout_seconds"] = tool.timeout_seconds
            doc["call_format"] = {
                "method": "tools/call",
                "params": {
                    "name": doc["name"],
                    "arguments": {
                        prop: f"<{prop_schema.get('type', 'any')}>"
                        for prop, prop_schema in doc.get(
                            "inputSchema", {},
                        ).get("properties", {}).items()
                    },
                },
            }
            agent_tools.append(doc)

        is_external = agent_id.startswith(EXTERNAL_AGENT_PREFIX)
        agents_doc[agent_id] = {
            "agent_id": agent_id,
            "is_external": is_external,
            "tool_count": len(agent_tools),
            "tools": agent_tools,
        }

    return {
        "data": {
            "protocol": "MCP/JSON-RPC 2.0",
            "total_tools": sum(len(tools) for tools in visible.values()),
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
                        "params": {"name": "<name from tools/list>", "arguments": {}},
                    },
                },
            },
        },
        "error": None,
    }


@router.get("/mcp/health")
async def mcp_health() -> dict[str, Any]:
    """MCP server health check."""
    visible = capability_registry.tools_by_agent(get_tenant_id(), external=True)
    return {
        "data": {
            "status": "ok",
            "tools_registered": sum(len(tools) for tools in visible.values()),
            "agents_connected": len(visible),
            "protocol": "MCP/JSON-RPC 2.0",
        },
        "error": None,
    }
