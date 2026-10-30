"""Tests for schema versioning in ExternalAgentConnector.rediscover().

Verifies that rediscover() detects version changes, schema changes, and
removed tools, logging appropriate warnings for each case.

Uses unittest.mock to patch httpx.AsyncClient so no real HTTP calls are made.
"""
from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agenttel_server.agents.capabilities import capability_registry
from agenttel_server.mcp.external_agent import ExternalAgentConnector
from agenttel_server.mcp.models import ExternalMcpServer

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_server(name: str = "test_server") -> ExternalMcpServer:
    """Create a test ExternalMcpServer."""
    return ExternalMcpServer(
        name=name,
        url="http://mock-mcp.internal:8091/mcp",
        auth_token="test-token",
        tenant_id="test-tenant",
    )


def _make_tools_list_response(tools: list[dict[str, Any]]) -> dict[str, Any]:
    """Build a JSON-RPC tools/list response body."""
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {"tools": tools},
    }


def _mock_httpx_response(body: dict[str, Any], status_code: int = 200) -> MagicMock:
    """Create a mock httpx.Response."""
    mock_resp = MagicMock()
    mock_resp.status_code = status_code
    mock_resp.json.return_value = body
    mock_resp.raise_for_status = MagicMock()
    return mock_resp


def _patch_httpx_client(response_body: dict[str, Any]) -> Any:
    """Create a context manager that patches httpx.AsyncClient to return a fixed response."""
    mock_response = _mock_httpx_response(response_body)

    mock_client_instance = AsyncMock()
    mock_client_instance.post = AsyncMock(return_value=mock_response)
    mock_client_instance.__aenter__ = AsyncMock(return_value=mock_client_instance)
    mock_client_instance.__aexit__ = AsyncMock(return_value=False)

    return patch("agenttel_server.mcp.external_agent.httpx.AsyncClient", return_value=mock_client_instance)


# ---------------------------------------------------------------------------
# Fixture
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _cleanup_registry():
    """Ensure capability_registry is clean before and after each test."""
    capability_registry.unregister_tools("external:test_server", tenant_id="test-tenant")
    yield
    capability_registry.unregister_tools("external:test_server", tenant_id="test-tenant")


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


TOOL_V1 = {
    "name": "deploy_check",
    "description": "Check deployment readiness",
    "inputSchema": {
        "type": "object",
        "properties": {"environment": {"type": "string"}},
        "required": ["environment"],
    },
    "version": "1.0.0",
}

TOOL_V2_VERSION_CHANGE = {
    **TOOL_V1,
    "version": "2.0.0",
}

TOOL_V2_SCHEMA_CHANGE = {
    "name": "deploy_check",
    "description": "Check deployment readiness",
    "inputSchema": {
        "type": "object",
        "properties": {
            "environment": {"type": "string"},
            "region": {"type": "string"},
        },
        "required": ["environment", "region"],
    },
    "version": "2.0.0",
}

TOOL_EXTRA = {
    "name": "rollback",
    "description": "Rollback a deployment to previous version",
    "inputSchema": {
        "type": "object",
        "properties": {"deployment_id": {"type": "string"}},
        "required": ["deployment_id"],
    },
    "version": "1.0.0",
}


@pytest.mark.asyncio
async def test_rediscover_same_schema_no_warnings(caplog: pytest.LogCaptureFixture) -> None:
    """Rediscovery with identical schemas produces no warnings."""
    connector = ExternalAgentConnector()
    server = _make_server()

    response_body = _make_tools_list_response([TOOL_V1])

    # Initial connect
    with _patch_httpx_client(response_body):
        await connector.connect(server)

    # Rediscover with the same schema
    with _patch_httpx_client(response_body):
        with caplog.at_level(logging.WARNING, logger="agenttel_server.mcp.external_agent"):
            caplog.clear()
            await connector.rediscover("test_server", "test-tenant")

    # No version/schema/removal warnings should be logged
    warning_messages = [r.message for r in caplog.records if r.levelno >= logging.WARNING]
    version_warnings = [m for m in warning_messages if "Version change" in m or "Schema change" in m or "removed" in m.lower()]
    assert len(version_warnings) == 0, f"Unexpected warnings: {version_warnings}"


@pytest.mark.asyncio
async def test_rediscover_version_change_warns(caplog: pytest.LogCaptureFixture) -> None:
    """Rediscovery detects version change (1.0.0 -> 2.0.0) and logs a warning."""
    connector = ExternalAgentConnector()
    server = _make_server()

    # Initial connect with v1
    with _patch_httpx_client(_make_tools_list_response([TOOL_V1])):
        await connector.connect(server)

    # Rediscover with v2 (version change only)
    with _patch_httpx_client(_make_tools_list_response([TOOL_V2_VERSION_CHANGE])):
        with caplog.at_level(logging.WARNING, logger="agenttel_server.mcp.external_agent"):
            caplog.clear()
            await connector.rediscover("test_server", "test-tenant")

    warning_messages = [r.message for r in caplog.records if r.levelno >= logging.WARNING]
    version_warnings = [m for m in warning_messages if "Version change" in m]
    assert len(version_warnings) >= 1, (
        f"Expected version change warning, got warnings: {warning_messages}"
    )
    # Verify the warning mentions the old and new versions
    assert any("1.0.0" in m and "2.0.0" in m for m in version_warnings), (
        f"Version warning should mention 1.0.0 and 2.0.0: {version_warnings}"
    )


@pytest.mark.asyncio
async def test_rediscover_schema_change_warns(caplog: pytest.LogCaptureFixture) -> None:
    """Rediscovery detects inputSchema property changes and logs a warning."""
    connector = ExternalAgentConnector()
    server = _make_server()

    # Initial connect with v1 schema
    with _patch_httpx_client(_make_tools_list_response([TOOL_V1])):
        await connector.connect(server)

    # Rediscover with changed schema (added 'region' property)
    with _patch_httpx_client(_make_tools_list_response([TOOL_V2_SCHEMA_CHANGE])):
        with caplog.at_level(logging.WARNING, logger="agenttel_server.mcp.external_agent"):
            caplog.clear()
            await connector.rediscover("test_server", "test-tenant")

    warning_messages = [r.message for r in caplog.records if r.levelno >= logging.WARNING]
    schema_warnings = [m for m in warning_messages if "Schema change" in m or "inputSchema" in m.lower()]
    assert len(schema_warnings) >= 1, (
        f"Expected schema change warning, got warnings: {warning_messages}"
    )


@pytest.mark.asyncio
async def test_rediscover_removed_tool_warns(caplog: pytest.LogCaptureFixture) -> None:
    """Rediscovery detects a tool removed from the server and logs a warning."""
    connector = ExternalAgentConnector()
    server = _make_server()

    # Initial connect with two tools
    with _patch_httpx_client(_make_tools_list_response([TOOL_V1, TOOL_EXTRA])):
        await connector.connect(server)

    # Verify both tools were registered
    tools = capability_registry.get_tools("external:test_server", tenant_id="test-tenant")
    assert len(tools) == 2

    # Rediscover with only one tool (TOOL_EXTRA removed)
    with _patch_httpx_client(_make_tools_list_response([TOOL_V1])):
        with caplog.at_level(logging.WARNING, logger="agenttel_server.mcp.external_agent"):
            caplog.clear()
            await connector.rediscover("test_server", "test-tenant")

    warning_messages = [r.message for r in caplog.records if r.levelno >= logging.WARNING]
    removed_warnings = [m for m in warning_messages if "removed" in m.lower() or "rollback" in m.lower()]
    assert len(removed_warnings) >= 1, (
        f"Expected removal warning for 'rollback' tool, got warnings: {warning_messages}"
    )
