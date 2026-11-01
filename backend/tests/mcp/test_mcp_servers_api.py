"""Tests for the external MCP server management API (agenttel_server/api/mcp_servers.py).

Validates POST /api/mcp/servers, GET /api/mcp/servers,
DELETE /api/mcp/servers/{name}, and POST /api/mcp/servers/{name}/rediscover
using httpx.AsyncClient against a test FastAPI app with mocked
ExternalAgentConnector methods.
"""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import FastAPI

from agenttel_server.api.mcp_servers import router
from agenttel_server.mcp.models import (
    ExternalMcpServer,
    ExternalMcpServerStatus,
    McpToolSchema,
)
from agenttel_server.platform.context import get_tenant_id

# ---------------------------------------------------------------------------
# Test app — mounts the MCP servers API router directly
# ---------------------------------------------------------------------------

test_app = FastAPI()
test_app.include_router(router)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_server(
    name: str = "deploy_server",
    url: str = "http://deploy.example.com/mcp",
    status: ExternalMcpServerStatus = ExternalMcpServerStatus.CONNECTED,
    tools_discovered: int = 2,
) -> ExternalMcpServer:
    """Create a test ExternalMcpServer instance."""
    return ExternalMcpServer(
        name=name,
        url=url,
        auth_token="test-token",
        tenant_id=get_tenant_id(),  # the caller's: a server of another tenant's is a 404
        status=status,
        tools_discovered=tools_discovered,
        last_connected_at=datetime.now(timezone.utc),
        last_error=None,
    )


def _make_tool_schemas() -> list[McpToolSchema]:
    """Create sample discovered McpToolSchema objects."""
    return [
        McpToolSchema(
            name="get_deploy_status",
            description="Get deployment status",
            input_schema={
                "type": "object",
                "properties": {"env": {"type": "string"}},
                "required": ["env"],
            },
            version="1.0.0",
        ),
        McpToolSchema(
            name="list_releases",
            description="List recent releases",
            input_schema={
                "type": "object",
                "properties": {"service": {"type": "string"}},
                "required": ["service"],
            },
            version="1.0.0",
        ),
    ]


CONNECTOR_PATH = "agenttel_server.api.mcp_servers.external_agent_connector"


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_register_server_returns_discovered_tools() -> None:
    """POST /api/mcp/servers registers a server and returns discovered tools."""
    tool_schemas = _make_tool_schemas()

    async def _mock_connect(server: ExternalMcpServer) -> list[McpToolSchema]:
        """Simulate real connect: update server status and return tools."""
        server.status = ExternalMcpServerStatus.CONNECTED
        server.tools_discovered = len(tool_schemas)
        return tool_schemas

    with patch(f"{CONNECTOR_PATH}.get_server", return_value=None), \
         patch(f"{CONNECTOR_PATH}.connect", side_effect=_mock_connect):

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=test_app),
            base_url="http://test",
        ) as client:
            resp = await client.post("/api/mcp/servers", json={
                "name": "deploy_server",
                "url": "http://deploy.example.com/mcp",
                "auth_token": "secret-123",
            })

    assert resp.status_code == 200
    body = resp.json()

    assert body["error"] is None
    data = body["data"]
    assert data["name"] == "deploy_server"
    assert data["url"] == "http://deploy.example.com/mcp"
    assert data["status"] == "connected"
    assert data["tools_discovered"] == 2
    assert "get_deploy_status" in data["tools"]
    assert "list_releases" in data["tools"]


@pytest.mark.asyncio
async def test_register_duplicate_server_returns_409() -> None:
    """POST /api/mcp/servers with a duplicate name returns 409 Conflict."""
    existing = _make_server()

    with patch(f"{CONNECTOR_PATH}.get_server", return_value=existing):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=test_app),
            base_url="http://test",
        ) as client:
            resp = await client.post("/api/mcp/servers", json={
                "name": "deploy_server",
                "url": "http://deploy.example.com/mcp",
            })

    assert resp.status_code == 409
    assert "already registered" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_register_unreachable_server_returns_502() -> None:
    """POST /api/mcp/servers with an unreachable URL returns 502 Bad Gateway."""
    with patch(f"{CONNECTOR_PATH}.get_server", return_value=None), \
         patch(
             f"{CONNECTOR_PATH}.connect",
             new_callable=AsyncMock,
             side_effect=ConnectionError("Connection refused"),
         ):

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=test_app),
            base_url="http://test",
        ) as client:
            resp = await client.post("/api/mcp/servers", json={
                "name": "bad_server",
                "url": "http://unreachable.example.com/mcp",
            })

    assert resp.status_code == 502
    assert "Failed to connect" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_list_servers_returns_registered_servers() -> None:
    """GET /api/mcp/servers returns a list of all registered servers."""
    servers = [
        _make_server("server_a", "http://a.example.com/mcp"),
        _make_server("server_b", "http://b.example.com/mcp"),
    ]

    with patch(f"{CONNECTOR_PATH}.list_servers", return_value=servers):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=test_app),
            base_url="http://test",
        ) as client:
            resp = await client.get("/api/mcp/servers")

    assert resp.status_code == 200
    body = resp.json()

    assert body["error"] is None
    data = body["data"]
    assert isinstance(data, list)
    assert len(data) == 2

    names = [s["name"] for s in data]
    assert "server_a" in names
    assert "server_b" in names

    # Each entry has expected fields
    entry = data[0]
    assert "url" in entry
    assert "status" in entry
    assert "tools_discovered" in entry


@pytest.mark.asyncio
async def test_delete_server_removes_it() -> None:
    """DELETE /api/mcp/servers/{name} removes the server and returns success."""
    existing = _make_server()

    with patch(f"{CONNECTOR_PATH}.get_server", return_value=existing), \
         patch(f"{CONNECTOR_PATH}.disconnect", new_callable=AsyncMock) as mock_disconnect:

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=test_app),
            base_url="http://test",
        ) as client:
            resp = await client.delete("/api/mcp/servers/deploy_server")

    assert resp.status_code == 200
    body = resp.json()

    assert body["error"] is None
    assert body["data"]["name"] == "deploy_server"
    assert body["data"]["status"] == "removed"

    mock_disconnect.assert_awaited_once_with("deploy_server", get_tenant_id())


@pytest.mark.asyncio
async def test_delete_unknown_server_returns_404() -> None:
    """DELETE /api/mcp/servers/{name} with unknown name returns 404."""
    with patch(f"{CONNECTOR_PATH}.get_server", return_value=None):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=test_app),
            base_url="http://test",
        ) as client:
            resp = await client.delete("/api/mcp/servers/nonexistent")

    assert resp.status_code == 404
    assert "not found" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_rediscover_returns_updated_tools() -> None:
    """POST /api/mcp/servers/{name}/rediscover returns updated tool list."""
    updated_schemas = _make_tool_schemas()
    # Add a new tool to simulate discovery of additional tools
    updated_schemas.append(McpToolSchema(
        name="rollback_deploy",
        description="Rollback a deployment",
        input_schema={
            "type": "object",
            "properties": {"deploy_id": {"type": "string"}},
            "required": ["deploy_id"],
        },
        version="1.0.0",
    ))

    with patch(f"{CONNECTOR_PATH}.get_server", return_value=_make_server()), patch(
        f"{CONNECTOR_PATH}.rediscover",
        new_callable=AsyncMock,
        return_value=updated_schemas,
    ):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=test_app),
            base_url="http://test",
        ) as client:
            resp = await client.post("/api/mcp/servers/deploy_server/rediscover")

    assert resp.status_code == 200
    body = resp.json()

    assert body["error"] is None
    data = body["data"]
    assert data["name"] == "deploy_server"
    assert data["tools_discovered"] == 3
    assert "get_deploy_status" in data["tools"]
    assert "list_releases" in data["tools"]
    assert "rollback_deploy" in data["tools"]
