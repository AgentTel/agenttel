"""Integration tests: external MCP tools alongside internal tools in capability_registry.

Verifies that external tools registered via the capability_registry work seamlessly
alongside internal agent tools — discovery, invocation, mixed listing, and error handling.
"""
from __future__ import annotations

import pytest
from pydantic import BaseModel

from agenttel_server.agents.capabilities import capability_registry
from agenttel_server.models.capabilities import (
    TOOL_FAILED_MESSAGE,
    AgentTool,
    ToolCallContext,
    ToolCallResult,
)

# ---------------------------------------------------------------------------
# Shared models and handlers
# ---------------------------------------------------------------------------


class DeployInput(BaseModel):
    environment: str


class DeployOutput(BaseModel):
    version: str
    deployed_at: str


async def mock_deploy_handler(
    inp: DeployInput, ctx: ToolCallContext,
) -> DeployOutput:
    return DeployOutput(version="v2.3.1", deployed_at="2024-01-01T00:00:00Z")


class HealthInput(BaseModel):
    service: str


class HealthOutput(BaseModel):
    status: str
    uptime_seconds: int


async def mock_health_handler(
    inp: HealthInput, ctx: ToolCallContext,
) -> HealthOutput:
    return HealthOutput(status="healthy", uptime_seconds=86400)


async def failing_handler(inp: BaseModel, ctx: ToolCallContext) -> None:
    raise RuntimeError("External service unavailable")


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def _register_external_tools():
    """Register mock external tools and clean up after the test."""
    external_tool = AgentTool(
        name="get_deployment_status",
        description="Get deployment status for an environment",
        input_schema=DeployInput,
        output_schema=DeployOutput,
        handler=mock_deploy_handler,
        when_to_use="Check deployment status, version info",
        tags=["external", "mock_server", "deployment"],
    )
    capability_registry.register_tools("external:mock_server", [external_tool], tenant_id="test-tenant")
    yield
    capability_registry.unregister_tools("external:mock_server", tenant_id="test-tenant")


@pytest.fixture()
def _register_internal_tools():
    """Register mock internal agent tools and clean up after the test."""
    internal_tool = AgentTool(
        name="check_health",
        description="Check service health and uptime status",
        input_schema=HealthInput,
        output_schema=HealthOutput,
        handler=mock_health_handler,
        when_to_use="Check service health, uptime, availability",
        tags=["internal", "health", "monitoring"],
    )
    capability_registry.register_tools("slo_agent", [internal_tool])
    yield
    capability_registry.unregister_tools("slo_agent")


@pytest.fixture()
def _register_failing_external_tool():
    """Register an external tool with a failing handler."""

    class FailInput(BaseModel):
        target: str = "default"

    class FailOutput(BaseModel):
        result: str = ""

    tool = AgentTool(
        name="flaky_tool",
        description="A tool that always fails for testing error paths",
        input_schema=FailInput,
        output_schema=FailOutput,
        handler=failing_handler,
        when_to_use="Test error handling",
        tags=["external", "failing_server"],
    )
    capability_registry.register_tools("external:failing_server", [tool], tenant_id="test-tenant")
    yield
    capability_registry.unregister_tools("external:failing_server", tenant_id="test-tenant")


def _make_context() -> ToolCallContext:
    return ToolCallContext(tenant_id="test-tenant", caller_agent_id="mcp")


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.usefixtures("_register_external_tools")
async def test_external_tool_not_in_find_tools() -> None:
    """find_tools is what an agent picks from: an external server's tools are for a person over /mcp, so it never
    finds one, its own tenant's either."""
    results = capability_registry.find_tools(need="deployment status", tenant_id="test-tenant")
    assert "get_deployment_status" not in [t.name for t in results]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_register_external_tools")
async def test_external_tool_callable_via_call_tool() -> None:
    """call_tool invokes external tool handler and returns typed result."""
    result: ToolCallResult = await capability_registry.call_tool(
        agent_id="external:mock_server",
        tool_name="get_deployment_status",
        params={"environment": "prod"},
        context=_make_context(),
    )
    assert result.success is True
    assert result.error is None
    assert result.agent_id == "external:mock_server"
    assert result.tool_name == "get_deployment_status"
    assert isinstance(result.data, DeployOutput)
    assert result.data.version == "v2.3.1"
    assert result.data.deployed_at == "2024-01-01T00:00:00Z"
    assert result.latency_ms >= 0


@pytest.mark.asyncio
@pytest.mark.usefixtures("_register_external_tools", "_register_internal_tools")
async def test_external_tools_alongside_internal() -> None:
    """list_all_tools has the built-in agents' tools; what a person over /mcp sees has the tenant's own too."""
    names = [t.name for t in capability_registry.list_all_tools(tenant_id="test-tenant")]
    assert "check_health" in names, "Internal tool missing from list_all_tools"
    assert "get_deployment_status" not in names, "An external tool reached list_all_tools"
    seen = {t.name for tools in capability_registry.tools_by_agent("test-tenant", external=True).values() for t in tools}
    assert {"get_deployment_status", "check_health"} <= seen

    # Verify they belong to distinct agent IDs
    external_tools = capability_registry.get_tools("external:mock_server", tenant_id="test-tenant")
    internal_tools = capability_registry.get_tools("slo_agent")
    assert len(external_tools) >= 1
    assert len(internal_tools) >= 1

    external_names = [t.name for t in external_tools]
    internal_names = [t.name for t in internal_tools]
    assert "get_deployment_status" in external_names
    assert "check_health" in internal_names


@pytest.mark.asyncio
@pytest.mark.usefixtures("_register_failing_external_tool")
async def test_external_tool_failure_returns_error() -> None:
    """A tool handler that raises returns a ToolCallResult with error, not an exception."""
    result: ToolCallResult = await capability_registry.call_tool(
        agent_id="external:failing_server",
        tool_name="flaky_tool",
        params={"target": "staging"},
        context=_make_context(),
    )
    assert result.success is False
    assert result.error is not None
    assert result.error.code.value == "HANDLER_ERROR"
    assert "External service unavailable" not in result.error.message  # its text stays in the log
    assert result.error.message == TOOL_FAILED_MESSAGE
    assert result.agent_id == "external:failing_server"
    assert result.tool_name == "flaky_tool"
    assert result.latency_ms >= 0
