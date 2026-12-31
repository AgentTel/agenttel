"""Tests for the FastAPI MCP router (agenttel_server/mcp/router.py).

Validates JSON-RPC 2.0 endpoints (POST /mcp), documentation (GET /mcp/docs),
and health check (GET /mcp/health) using httpx.AsyncClient against a test app
that directly mounts the MCP router.
"""
from __future__ import annotations

import json

import httpx
import pytest
from fastapi import FastAPI
from pydantic import BaseModel, Field

from agenttel_server.agents.capabilities import capability_registry
from agenttel_server.mcp.router import router as mcp_router
from agenttel_server.models.capabilities import AgentTool, ToolCallContext

# ---------------------------------------------------------------------------
# Test app — mounts the MCP router directly (no settings gate)
# ---------------------------------------------------------------------------

test_app = FastAPI()
test_app.include_router(mcp_router)


# ---------------------------------------------------------------------------
# Helper models and handler for mock tools
# ---------------------------------------------------------------------------


class _MockInput(BaseModel):
    service: str
    window_minutes: int = Field(default=60)


class _MockOutput(BaseModel):
    status: str
    healthy: bool


async def _mock_handler(inp: _MockInput, ctx: ToolCallContext) -> _MockOutput:
    return _MockOutput(status="ok", healthy=True)


def _register_mock_tool(agent_id: str = "test_agent") -> None:
    """Register a mock tool in capability_registry for router tests."""
    capability_registry.register_tools(agent_id, [
        AgentTool(
            name="check_health",
            description="Check the health of a service endpoint",
            input_schema=_MockInput,
            output_schema=_MockOutput,
            handler=_mock_handler,
            when_to_use="Use when checking service health status",
            tags=["health", "monitoring"],
            version="1.0.0",
        ),
    ])


def _cleanup_mock_tool(agent_id: str = "test_agent") -> None:
    """Remove mock tool from capability_registry."""
    capability_registry.unregister_tools(agent_id)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tools_list_returns_valid_jsonrpc() -> None:
    """POST /mcp with tools/list returns a valid JSON-RPC 2.0 response
    containing the registered tools."""
    _register_mock_tool()
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=test_app),
            base_url="http://test",
        ) as client:
            resp = await client.post("/mcp", json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/list",
            })

        assert resp.status_code == 200
        body = resp.json()

        # JSON-RPC 2.0 envelope
        assert body["jsonrpc"] == "2.0"
        assert body["id"] == 1
        assert "result" in body
        assert "error" not in body or body.get("error") is None

        # tools/list result
        tools = body["result"]["tools"]
        assert isinstance(tools, list)
        assert len(tools) >= 1

        tool_names = [t["name"] for t in tools]
        assert "test_agent_check_health" in tool_names

        # Each tool has MCP-required keys
        check = next(t for t in tools if t["name"] == "test_agent_check_health")
        assert "description" in check
        assert "inputSchema" in check
        assert check["inputSchema"]["type"] == "object"
    finally:
        _cleanup_mock_tool()


@pytest.mark.asyncio
async def test_tools_call_returns_tool_result() -> None:
    """POST /mcp with tools/call invokes the handler and returns MCP content."""
    _register_mock_tool()
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=test_app),
            base_url="http://test",
        ) as client:
            resp = await client.post("/mcp", json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "test_agent_check_health",
                    "arguments": {"service": "api-gateway", "window_minutes": 30},
                },
            })

        assert resp.status_code == 200
        body = resp.json()

        assert body["jsonrpc"] == "2.0"
        assert body["id"] == 2
        assert "result" in body

        result = body["result"]
        assert result["isError"] is False
        assert isinstance(result["content"], list)
        assert len(result["content"]) >= 1
        assert result["content"][0]["type"] == "text"

        # Parse the text content — should be the handler's output
        data = json.loads(result["content"][0]["text"])
        assert data["status"] == "ok"
        assert data["healthy"] is True
    finally:
        _cleanup_mock_tool()


@pytest.mark.asyncio
async def test_malformed_json_returns_parse_error() -> None:
    """POST /mcp with malformed JSON returns JSON-RPC -32700 and status 400."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=test_app),
        base_url="http://test",
    ) as client:
        resp = await client.post(
            "/mcp",
            content=b"{not valid json",
            headers={"Content-Type": "application/json"},
        )

    assert resp.status_code == 400
    body = resp.json()

    assert body["jsonrpc"] == "2.0"
    assert body["id"] is None
    assert body["error"]["code"] == -32700
    assert "Parse error" in body["error"]["message"]


@pytest.mark.asyncio
async def test_mcp_docs_returns_tool_list_with_schemas_and_agents() -> None:
    """GET /mcp/docs returns tool documentation grouped by agent."""
    _register_mock_tool()
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=test_app),
            base_url="http://test",
        ) as client:
            resp = await client.get("/mcp/docs")

        assert resp.status_code == 200
        body = resp.json()

        assert "data" in body
        assert body["error"] is None

        data = body["data"]
        assert data["protocol"] == "MCP/JSON-RPC 2.0"
        assert data["total_tools"] >= 1
        assert data["total_agents"] >= 1

        # Agent grouping
        assert "test_agent" in data["agents"]
        agent_doc = data["agents"]["test_agent"]
        assert agent_doc["agent_id"] == "test_agent"
        assert agent_doc["is_external"] is False
        assert agent_doc["tool_count"] >= 1

        # Tool documentation includes extended fields
        tool_doc = agent_doc["tools"][0]
        assert "name" in tool_doc
        assert "inputSchema" in tool_doc
        assert "when_to_use" in tool_doc
        assert "tags" in tool_doc
        assert "call_format" in tool_doc
        assert "examples" in tool_doc
        assert "timeout_seconds" in tool_doc
    finally:
        _cleanup_mock_tool()


@pytest.mark.asyncio
async def test_mcp_health_returns_status_ok() -> None:
    """GET /mcp/health returns status ok with tool and agent counts."""
    _register_mock_tool()
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=test_app),
            base_url="http://test",
        ) as client:
            resp = await client.get("/mcp/health")

        assert resp.status_code == 200
        body = resp.json()

        assert "data" in body
        assert body["error"] is None

        data = body["data"]
        assert data["status"] == "ok"
        assert data["tools_registered"] >= 1
        assert data["agents_connected"] >= 1
        assert data["protocol"] == "MCP/JSON-RPC 2.0"
    finally:
        _cleanup_mock_tool()


@pytest.mark.asyncio
async def test_post_mcp_content_type_is_json() -> None:
    """POST /mcp responses have Content-Type application/json."""
    _register_mock_tool()
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=test_app),
            base_url="http://test",
        ) as client:
            resp = await client.post("/mcp", json={
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/list",
            })

        assert resp.status_code == 200
        assert "application/json" in resp.headers["content-type"]
    finally:
        _cleanup_mock_tool()
