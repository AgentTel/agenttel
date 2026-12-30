"""Integration tests: MCP JSON-RPC protocol compliance on all registered tools.

Uses McpJsonRpcHandler directly (no HTTP) to verify that tools/list and tools/call
produce valid JSON-RPC 2.0 envelopes for every registered tool.
"""
from __future__ import annotations

from typing import Any

import pytest
from pydantic import BaseModel

from agenttel_server.agents.capabilities import capability_registry
from agenttel_server.mcp.server import McpJsonRpcHandler
from agenttel_server.models.capabilities import AgentTool, ToolCallContext

# ---------------------------------------------------------------------------
# Mock models and handlers
# ---------------------------------------------------------------------------


class MetricsInput(BaseModel):
    service: str
    window_minutes: int = 60


class MetricsOutput(BaseModel):
    latency_p99: float
    error_rate: float


class IncidentInput(BaseModel):
    incident_id: str


class IncidentOutput(BaseModel):
    status: str
    severity: str


class BudgetInput(BaseModel):
    slo_id: str


class BudgetOutput(BaseModel):
    remaining: float
    burn_rate: float


async def mock_metrics_handler(
    inp: MetricsInput, ctx: ToolCallContext,
) -> MetricsOutput:
    return MetricsOutput(latency_p99=42.5, error_rate=0.01)


async def mock_incident_handler(
    inp: IncidentInput, ctx: ToolCallContext,
) -> IncidentOutput:
    return IncidentOutput(status="resolved", severity="high")


async def mock_budget_handler(
    inp: BudgetInput, ctx: ToolCallContext,
) -> BudgetOutput:
    return BudgetOutput(remaining=0.75, burn_rate=1.2)


# ---------------------------------------------------------------------------
# Fixture: register 3 tools across 2 agents
# ---------------------------------------------------------------------------


@pytest.fixture()
def handler_and_tools():
    """Register 3 mock tools across 2 agents and return the handler."""
    tool_metrics = AgentTool(
        name="get_metrics",
        description="Get service latency and error metrics",
        input_schema=MetricsInput,
        output_schema=MetricsOutput,
        handler=mock_metrics_handler,
        when_to_use="Check service performance metrics",
        tags=["metrics", "monitoring"],
        version="1.0.0",
    )
    tool_incident = AgentTool(
        name="get_incident",
        description="Get incident details and severity",
        input_schema=IncidentInput,
        output_schema=IncidentOutput,
        handler=mock_incident_handler,
        when_to_use="Look up incident information",
        tags=["incidents"],
        version="2.0.0",
    )
    tool_budget = AgentTool(
        name="get_error_budget",
        description="Get SLO error budget remaining and burn rate",
        input_schema=BudgetInput,
        output_schema=BudgetOutput,
        handler=mock_budget_handler,
        when_to_use="Check error budget burn rate",
        tags=["slo", "budget"],
        version="1.1.0",
    )

    capability_registry.register_tools("test_agent_a", [tool_metrics, tool_incident])
    capability_registry.register_tools("test_agent_b", [tool_budget])

    yield McpJsonRpcHandler()

    capability_registry.unregister_tools("test_agent_a")
    capability_registry.unregister_tools("test_agent_b")


def _jsonrpc_request(method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build a valid JSON-RPC 2.0 request."""
    req: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        req["params"] = params
    return req


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tools_list_returns_all_tools(handler_and_tools: McpJsonRpcHandler) -> None:
    """tools/list returns all 3 registered tools with valid schemas."""
    handler = handler_and_tools
    response = await handler.handle(
        _jsonrpc_request("tools/list"), tenant_id="test", can_write=True,
    )

    assert response["jsonrpc"] == "2.0"
    assert response["id"] == 1
    assert "result" in response

    tools = response["result"]["tools"]
    names = {t["name"] for t in tools}
    assert "test_agent_a_get_metrics" in names
    assert "test_agent_a_get_incident" in names
    assert "test_agent_b_get_error_budget" in names
    assert len(tools) >= 3


@pytest.mark.asyncio
async def test_tools_list_schema_compliance(handler_and_tools: McpJsonRpcHandler) -> None:
    """Each tool in tools/list has name, description, inputSchema (type=object), and version."""
    handler = handler_and_tools
    response = await handler.handle(
        _jsonrpc_request("tools/list"), tenant_id="test", can_write=True,
    )

    tools = response["result"]["tools"]
    for tool in tools:
        # name must be non-empty
        assert "name" in tool and isinstance(tool["name"], str) and len(tool["name"]) > 0, (
            f"Tool missing or empty 'name': {tool}"
        )
        # description must be non-empty
        assert "description" in tool and isinstance(tool["description"], str) and len(tool["description"]) > 0, (
            f"Tool '{tool.get('name')}' missing or empty 'description'"
        )
        # inputSchema with type=object
        assert "inputSchema" in tool, f"Tool '{tool['name']}' missing 'inputSchema'"
        input_schema = tool["inputSchema"]
        assert input_schema.get("type") == "object", (
            f"Tool '{tool['name']}' inputSchema.type is not 'object': {input_schema.get('type')}"
        )
        # version present
        assert "version" in tool and isinstance(tool["version"], str), (
            f"Tool '{tool['name']}' missing 'version'"
        )


@pytest.mark.asyncio
async def test_tools_call_valid_returns_success(handler_and_tools: McpJsonRpcHandler) -> None:
    """Calling each registered tool with valid params returns a JSON-RPC success envelope."""
    handler = handler_and_tools
    test_cases = [
        ("test_agent_a_get_metrics", {"service": "api-gateway", "window_minutes": 30}),
        ("test_agent_a/get_incident", {"incident_id": "INC-001"}),
        ("test_agent_b_get_error_budget", {"slo_id": "SLO-001"}),
    ]

    for tool_name, args in test_cases:
        response = await handler.handle(
            _jsonrpc_request("tools/call", {"name": tool_name, "arguments": args}),
            tenant_id="test", can_write=True,
        )
        assert response["jsonrpc"] == "2.0", f"Missing jsonrpc for {tool_name}"
        assert response["id"] == 1, f"Missing id for {tool_name}"
        assert "result" in response, f"Tool '{tool_name}' returned error: {response.get('error')}"
        assert response["result"]["isError"] is False, f"Tool '{tool_name}' isError should be False"
        assert len(response["result"]["content"]) >= 1, f"Tool '{tool_name}' returned empty content"


@pytest.mark.asyncio
async def test_tools_call_unknown_returns_error(handler_and_tools: McpJsonRpcHandler) -> None:
    """Calling a nonexistent tool returns JSON-RPC error code -32601."""
    handler = handler_and_tools
    response = await handler.handle(
        _jsonrpc_request("tools/call", {"name": "nonexistent_tool", "arguments": {}}),
        tenant_id="test", can_write=True,
    )

    assert response["jsonrpc"] == "2.0"
    assert response["id"] == 1
    assert "error" in response
    assert response["error"]["code"] == -32601
    assert "not found" in response["error"]["message"].lower() or "nonexistent" in response["error"]["message"].lower()


@pytest.mark.asyncio
async def test_tools_call_all_have_valid_envelope(handler_and_tools: McpJsonRpcHandler) -> None:
    """Every tool response has jsonrpc='2.0' and id field, even with empty args."""
    handler = handler_and_tools

    # Get all tool names
    list_resp = await handler.handle(
        _jsonrpc_request("tools/list"), tenant_id="test", can_write=True,
    )
    tool_names = [t["name"] for t in list_resp["result"]["tools"]]

    for tool_name in tool_names:
        response = await handler.handle(
            _jsonrpc_request("tools/call", {"name": tool_name, "arguments": {}}),
            tenant_id="test", can_write=True,
        )
        # Every response must have the JSON-RPC envelope fields
        assert response.get("jsonrpc") == "2.0", (
            f"Tool '{tool_name}': response missing jsonrpc='2.0'"
        )
        assert "id" in response, (
            f"Tool '{tool_name}': response missing 'id' field"
        )
        # Must be either result or error — not neither
        assert "result" in response or "error" in response, (
            f"Tool '{tool_name}': response has neither 'result' nor 'error'"
        )


@pytest.mark.asyncio
async def test_no_500_on_any_tool(handler_and_tools: McpJsonRpcHandler) -> None:
    """Iterate all registered tools, call with empty args. Verify no response is malformed."""
    handler = handler_and_tools

    list_resp = await handler.handle(
        _jsonrpc_request("tools/list"), tenant_id="test", can_write=True,
    )
    tool_names = [t["name"] for t in list_resp["result"]["tools"]]

    for tool_name in tool_names:
        response = await handler.handle(
            _jsonrpc_request("tools/call", {"name": tool_name, "arguments": {}}),
            tenant_id="test", can_write=True,
        )
        # The response must always have the jsonrpc field — absence indicates server crash
        assert "jsonrpc" in response, (
            f"Tool '{tool_name}': response missing 'jsonrpc' field — possible server error"
        )
        assert response["jsonrpc"] == "2.0"
        # id field must be preserved from request
        assert "id" in response, (
            f"Tool '{tool_name}': response missing 'id' field"
        )
