"""Tests for McpJsonRpcHandler — the MCP JSON-RPC 2.0 server layer.

Validates request routing, tool invocation, error codes, and tenant context
passing through the JSON-RPC handler into capability_registry.
"""
from __future__ import annotations

import json

import pytest
from pydantic import BaseModel

from agenttel_server.agents.capabilities import capability_registry
from agenttel_server.mcp.server import McpJsonRpcHandler
from agenttel_server.models.capabilities import AgentTool, ToolCallContext

# ---------------------------------------------------------------------------
# Mock tool models and handler
# ---------------------------------------------------------------------------

AGENT_ID = "test_agent"
TENANT_ID = "tenant-mcp-test"


class MockInput(BaseModel):
    service: str


class MockOutput(BaseModel):
    status: str


# Capture the context passed to the handler for assertion
_captured_contexts: list[ToolCallContext] = []


async def mock_handler(inp: MockInput, ctx: ToolCallContext) -> MockOutput:
    """Mock handler that records context and returns a fixed response."""
    _captured_contexts.append(ctx)
    return MockOutput(status="healthy")


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def register_mock_tool():
    """Register a mock tool before each test, clean up after."""
    _captured_contexts.clear()
    tool = AgentTool(
        name="get_health",
        description="Get service health status",
        input_schema=MockInput,
        output_schema=MockOutput,
        handler=mock_handler,
    )
    capability_registry.register_tools(AGENT_ID, [tool])
    yield
    capability_registry.unregister_tools(AGENT_ID)


@pytest.fixture
def handler() -> McpJsonRpcHandler:
    return McpJsonRpcHandler()


def _rpc_request(method: str, params: dict | None = None, req_id: int = 1) -> dict:
    """Build a valid JSON-RPC 2.0 request."""
    body: dict = {"jsonrpc": "2.0", "method": method, "id": req_id}
    if params is not None:
        body["params"] = params
    return body


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tools_list(handler: McpJsonRpcHandler) -> None:
    """tools/list returns all registered tools with MCP schemas."""
    body = _rpc_request("tools/list")
    resp = await handler.handle(body, TENANT_ID, can_write=True)

    assert resp["jsonrpc"] == "2.0"
    assert resp["id"] == 1
    assert "result" in resp

    tools = resp["result"]["tools"]
    assert len(tools) >= 1

    # Find our mock tool
    tool_names = [t["name"] for t in tools]
    assert "test_agent_get_health" in tool_names

    # Verify MCP schema structure
    our_tool = next(t for t in tools if t["name"] == "test_agent_get_health")
    assert our_tool["inputSchema"]["type"] == "object"
    assert "service" in our_tool["inputSchema"]["properties"]


@pytest.mark.asyncio
async def test_tools_call_success(handler: McpJsonRpcHandler) -> None:
    """tools/call invokes the mock tool and returns content with text."""
    body = _rpc_request("tools/call", {
        "name": "test_agent_get_health",
        "arguments": {"service": "api-gateway"},
    })
    resp = await handler.handle(body, TENANT_ID, can_write=True)

    assert resp["jsonrpc"] == "2.0"
    assert "result" in resp
    assert resp["result"]["isError"] is False

    content = resp["result"]["content"]
    assert len(content) == 1
    assert content[0]["type"] == "text"

    # Parse the text payload — should be the MockOutput as JSON
    data = json.loads(content[0]["text"])
    assert data["status"] == "healthy"


@pytest.mark.asyncio
async def test_tools_call_unknown_tool(handler: McpJsonRpcHandler) -> None:
    """Calling a tool that doesn't exist returns error code -32601."""
    body = _rpc_request("tools/call", {
        "name": "nonexistent_tool",
        "arguments": {},
    })
    resp = await handler.handle(body, TENANT_ID, can_write=True)

    assert "error" in resp
    assert resp["error"]["code"] == -32601
    assert "not found" in resp["error"]["message"].lower()


@pytest.mark.asyncio
async def test_tools_call_missing_name(handler: McpJsonRpcHandler) -> None:
    """tools/call without 'name' param returns error code -32602."""
    body = _rpc_request("tools/call", {"arguments": {"service": "x"}})
    resp = await handler.handle(body, TENANT_ID, can_write=True)

    assert "error" in resp
    assert resp["error"]["code"] == -32602
    assert "name" in resp["error"]["message"].lower()


@pytest.mark.asyncio
async def test_invalid_jsonrpc(handler: McpJsonRpcHandler) -> None:
    """Request missing jsonrpc field returns -32600 Invalid Request."""
    body = {"method": "tools/list", "id": 1}
    resp = await handler.handle(body, TENANT_ID, can_write=True)

    assert "error" in resp
    assert resp["error"]["code"] == -32600


@pytest.mark.asyncio
async def test_unknown_method(handler: McpJsonRpcHandler) -> None:
    """Unknown method returns -32601 Method not found."""
    body = _rpc_request("resources/list")
    resp = await handler.handle(body, TENANT_ID, can_write=True)

    assert "error" in resp
    assert resp["error"]["code"] == -32601
    assert "resources/list" in resp["error"]["message"]


@pytest.mark.asyncio
async def test_tools_call_agent_slash_format(handler: McpJsonRpcHandler) -> None:
    """'test_agent/get_health' resolves to the correct agent and tool."""
    body = _rpc_request("tools/call", {
        "name": f"{AGENT_ID}/get_health",
        "arguments": {"service": "payments"},
    })
    resp = await handler.handle(body, TENANT_ID, can_write=True)

    assert "result" in resp
    assert resp["result"]["isError"] is False

    data = json.loads(resp["result"]["content"][0]["text"])
    assert data["status"] == "healthy"


@pytest.mark.asyncio
async def test_tenant_id_passed_to_context(handler: McpJsonRpcHandler) -> None:
    """tenant_id from the handle() call is forwarded to ToolCallContext."""
    body = _rpc_request("tools/call", {
        "name": "test_agent_get_health",
        "arguments": {"service": "billing"},
    })
    await handler.handle(body, TENANT_ID, can_write=True)

    assert len(_captured_contexts) == 1
    ctx = _captured_contexts[0]
    assert ctx.tenant_id == TENANT_ID
    assert ctx.caller_agent_id == "mcp"
