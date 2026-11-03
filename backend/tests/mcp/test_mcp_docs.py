"""Tests for the /mcp/docs endpoint.

Uses a test FastAPI app with the MCP router mounted. Registers mock tools
in capability_registry and verifies the documentation response shape,
field completeness, and external tool markers.
"""
from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI
from pydantic import BaseModel

from agenttel_server.agents.capabilities import capability_registry
from agenttel_server.mcp.router import router as mcp_router
from agenttel_server.models.capabilities import AgentTool, ToolCallContext
from agenttel_server.platform.context import get_tenant_id

# ---------------------------------------------------------------------------
# Test app
# ---------------------------------------------------------------------------

test_app = FastAPI()
test_app.include_router(mcp_router)


# ---------------------------------------------------------------------------
# Mock models and handlers
# ---------------------------------------------------------------------------


class AlertInput(BaseModel):
    service: str
    threshold: float = 0.95


class AlertOutput(BaseModel):
    alert_id: str
    triggered: bool


class DeployInput(BaseModel):
    environment: str
    version: str = "latest"


class DeployOutput(BaseModel):
    status: str
    deployed_at: str


async def mock_alert_handler(
    inp: AlertInput, ctx: ToolCallContext,
) -> AlertOutput:
    return AlertOutput(alert_id="ALT-001", triggered=False)


async def mock_deploy_handler(
    inp: DeployInput, ctx: ToolCallContext,
) -> DeployOutput:
    return DeployOutput(status="deployed", deployed_at="2024-01-01T00:00:00Z")


# ---------------------------------------------------------------------------
# Fixture
# ---------------------------------------------------------------------------


@pytest.fixture()
def _register_docs_tools():
    """Register internal + external mock tools for docs tests."""
    internal_tool = AgentTool(
        name="check_alerts",
        description="Check active alerts for a service",
        input_schema=AlertInput,
        output_schema=AlertOutput,
        handler=mock_alert_handler,
        when_to_use="Check alert status, thresholds, and triggers",
        tags=["alerts", "monitoring"],
        version="1.0.0",
    )
    external_tool = AgentTool(
        name="get_deploy_status",
        description="Get deployment status from external CI/CD",
        input_schema=DeployInput,
        output_schema=DeployOutput,
        handler=mock_deploy_handler,
        when_to_use="Check external deployment pipeline status",
        tags=["external", "test", "deployment"],
        version="2.0.0",
    )

    capability_registry.register_tools("watcher_agent", [internal_tool])
    capability_registry.register_tools("external:test", [external_tool], tenant_id=get_tenant_id())
    yield
    capability_registry.unregister_tools("watcher_agent")
    capability_registry.unregister_tools("external:test", tenant_id=get_tenant_id())


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.usefixtures("_register_docs_tools")
async def test_docs_returns_agent_grouped_tools() -> None:
    """GET /mcp/docs returns data.total_tools and data.agents with entries."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=test_app), base_url="http://test",
    ) as client:
        resp = await client.get("/mcp/docs")

    assert resp.status_code == 200
    body = resp.json()

    assert "data" in body
    data = body["data"]
    assert "total_tools" in data
    assert data["total_tools"] >= 2
    assert "agents" in data
    assert len(data["agents"]) >= 2

    # Check that both our agents appear
    agent_ids = set(data["agents"].keys())
    assert "watcher_agent" in agent_ids
    assert "external:test" in agent_ids

    # Each agent entry has tools
    for _agent_id, agent_doc in data["agents"].items():
        assert "tools" in agent_doc
        assert "tool_count" in agent_doc
        assert agent_doc["tool_count"] == len(agent_doc["tools"])


@pytest.mark.asyncio
@pytest.mark.usefixtures("_register_docs_tools")
async def test_docs_tool_has_required_fields() -> None:
    """Each tool doc has name, description, inputSchema, when_to_use, tags, and call_format."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=test_app), base_url="http://test",
    ) as client:
        resp = await client.get("/mcp/docs")

    body = resp.json()
    required_fields = {"name", "description", "inputSchema", "when_to_use", "tags", "call_format"}

    for agent_id, agent_doc in body["data"]["agents"].items():
        for tool_doc in agent_doc["tools"]:
            missing = required_fields - set(tool_doc.keys())
            assert not missing, (
                f"Tool '{tool_doc.get('name', '?')}' on agent '{agent_id}' "
                f"missing required fields: {missing}"
            )
            # Type checks
            assert isinstance(tool_doc["name"], str) and len(tool_doc["name"]) > 0
            assert isinstance(tool_doc["description"], str) and len(tool_doc["description"]) > 0
            assert isinstance(tool_doc["inputSchema"], dict)
            assert isinstance(tool_doc["tags"], list)
            assert isinstance(tool_doc["call_format"], dict)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_register_docs_tools")
async def test_docs_call_format_valid() -> None:
    """call_format.params.name matches the tool name."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=test_app), base_url="http://test",
    ) as client:
        resp = await client.get("/mcp/docs")

    body = resp.json()

    for _agent_id, agent_doc in body["data"]["agents"].items():
        for tool_doc in agent_doc["tools"]:
            call_format = tool_doc["call_format"]
            assert "method" in call_format, f"Tool '{tool_doc['name']}' call_format missing 'method'"
            assert call_format["method"] == "tools/call"
            assert "params" in call_format, f"Tool '{tool_doc['name']}' call_format missing 'params'"
            assert call_format["params"]["name"] == tool_doc["name"], (
                f"Tool '{tool_doc['name']}': call_format.params.name "
                f"({call_format['params']['name']}) does not match tool name"
            )


@pytest.mark.asyncio
@pytest.mark.usefixtures("_register_docs_tools")
async def test_docs_external_tools_show_is_external() -> None:
    """Agents registered under 'external:*' have is_external=True in docs."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=test_app), base_url="http://test",
    ) as client:
        resp = await client.get("/mcp/docs")

    body = resp.json()
    agents = body["data"]["agents"]

    # External agent should have is_external=True
    assert "external:test" in agents
    assert agents["external:test"]["is_external"] is True

    # Internal agent should have is_external=False
    assert "watcher_agent" in agents
    assert agents["watcher_agent"]["is_external"] is False


@pytest.mark.asyncio
@pytest.mark.usefixtures("_register_docs_tools")
async def test_docs_usage_section() -> None:
    """data.usage contains list_tools and call_tool entries."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=test_app), base_url="http://test",
    ) as client:
        resp = await client.get("/mcp/docs")

    body = resp.json()
    data = body["data"]

    assert "usage" in data, "Missing 'usage' section in /mcp/docs response"
    usage = data["usage"]

    assert "list_tools" in usage, "Missing 'list_tools' in usage section"
    assert "call_tool" in usage, "Missing 'call_tool' in usage section"

    # list_tools should describe how to call tools/list
    list_tools = usage["list_tools"]
    assert "method" in list_tools
    assert "url" in list_tools
    assert "body" in list_tools
    assert list_tools["body"]["method"] == "tools/list"

    # call_tool should describe how to call tools/call
    call_tool = usage["call_tool"]
    assert "method" in call_tool
    assert "url" in call_tool
    assert "body" in call_tool
    assert call_tool["body"]["method"] == "tools/call"
