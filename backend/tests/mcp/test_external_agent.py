"""Tests for ExternalAgentConnector (agenttel_server/mcp/external_agent.py).

Validates connecting to external MCP servers, discovering tools,
proxy handler invocation, disconnecting, and re-discovery with
schema change detection.

External HTTP calls are mocked by patching httpx.AsyncClient.
"""
from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from agenttel_server.agents.capabilities import capability_registry
from agenttel_server.mcp.external_agent import ExternalAgentConnector
from agenttel_server.mcp.models import ExternalMcpServer, ExternalMcpServerStatus
from agenttel_server.models.capabilities import ToolCallContext

# ---------------------------------------------------------------------------
# Helpers — mock HTTP responses
# ---------------------------------------------------------------------------

def _tools_list_response(tools: list[dict[str, Any]]) -> dict[str, Any]:
    """Build a JSON-RPC tools/list response body."""
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {"tools": tools},
    }


def _tools_call_response(result_data: dict[str, Any]) -> dict[str, Any]:
    """Build a JSON-RPC tools/call response body."""
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "content": [{"type": "text", "text": json.dumps(result_data)}],
            "isError": False,
        },
    }


SAMPLE_TOOLS_V1 = [
    {
        "name": "get_deploy_status",
        "description": "Get deployment status for an environment",
        "inputSchema": {
            "type": "object",
            "properties": {"env": {"type": "string"}},
            "required": ["env"],
        },
        "version": "1.0.0",
    },
    {
        "name": "list_releases",
        "description": "List recent releases for a service",
        "inputSchema": {
            "type": "object",
            "properties": {
                "service": {"type": "string"},
                "limit": {"type": "integer"},
            },
            "required": ["service"],
        },
        "version": "1.0.0",
    },
]

SAMPLE_TOOLS_V2 = [
    {
        "name": "get_deploy_status",
        "description": "Get deployment status for an environment (v2)",
        "inputSchema": {
            "type": "object",
            "properties": {
                "env": {"type": "string"},
                "region": {"type": "string"},
            },
            "required": ["env", "region"],
        },
        "version": "2.0.0",
    },
    {
        "name": "list_releases",
        "description": "List recent releases for a service",
        "inputSchema": {
            "type": "object",
            "properties": {
                "service": {"type": "string"},
                "limit": {"type": "integer"},
            },
            "required": ["service"],
        },
        "version": "1.0.0",
    },
]


def _make_mock_post(
    tools_list_resp: dict[str, Any],
    tools_call_resp: dict[str, Any] | None = None,
) -> AsyncMock:
    """Create a mock for httpx.AsyncClient.post that returns appropriate responses."""

    async def _mock_post(url: str, **kwargs: Any) -> httpx.Response:
        body = kwargs.get("json", {})
        method = body.get("method", "")
        request = httpx.Request("POST", url)

        if method == "tools/list":
            return httpx.Response(200, json=tools_list_resp, request=request)
        elif method == "tools/call":
            resp = tools_call_resp or _tools_call_response({"version": "v2.3.1"})
            return httpx.Response(200, json=resp, request=request)
        if method.startswith("notifications/"):
            return httpx.Response(202, request=request)
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": body.get("id"), "error": {"code": -32601, "message": "Method not found"}}, request=request,
        )

    return AsyncMock(side_effect=_mock_post)


def _stream_from(post: AsyncMock) -> Any:
    """client.stream as the connector calls it, answering with what ``post`` answers."""

    @asynccontextmanager
    async def stream(_method: str, url: str, **kwargs: Any) -> AsyncIterator[httpx.Response]:
        yield await post(url, **kwargs)

    return stream


def _make_server(name: str = "test_server") -> ExternalMcpServer:
    """Create a test ExternalMcpServer."""
    return ExternalMcpServer(
        name=name,
        url="http://external-mcp.example.com/mcp",
        auth_token="test-token-123",
        tenant_id="default",
    )


def _cleanup(agent_id: str) -> None:
    """Remove tools from capability_registry."""
    capability_registry.unregister_tools(agent_id, tenant_id="default")


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_connect_discovers_tools() -> None:
    """connect() calls tools/list on external server and registers proxy tools
    in capability_registry under 'external:test_server'."""
    connector = ExternalAgentConnector()
    server = _make_server()
    agent_id = f"external:{server.name}"

    mock_post = _make_mock_post(_tools_list_response(SAMPLE_TOOLS_V1))

    try:
        with patch("agenttel_server.mcp.external_agent.httpx.AsyncClient") as MockClient:
            instance = AsyncMock()
            instance.post = mock_post
            instance.stream = _stream_from(instance.post)
            instance.__aenter__ = AsyncMock(return_value=instance)
            instance.__aexit__ = AsyncMock(return_value=False)
            MockClient.return_value = instance

            discovered = await connector.connect(server)

        # Verify discovered tools
        assert len(discovered) == 2
        tool_names = [t.name for t in discovered]
        assert "get_deploy_status" in tool_names
        assert "list_releases" in tool_names

        # Verify registered in capability_registry
        registered = capability_registry.get_tools(agent_id, tenant_id="default")
        assert len(registered) == 2
        registered_names = [t.name for t in registered]
        assert "get_deploy_status" in registered_names
        assert "list_releases" in registered_names

        # Verify server status
        assert server.status == ExternalMcpServerStatus.CONNECTED
        assert server.tools_discovered == 2
        assert server.last_connected_at is not None
        assert server.last_error is None

    finally:
        _cleanup(agent_id)


@pytest.mark.asyncio
async def test_proxy_handler_calls_external() -> None:
    """After connect, calling the proxy tool invokes tools/call on the
    external server and returns the parsed result."""
    connector = ExternalAgentConnector()
    server = _make_server()
    agent_id = f"external:{server.name}"

    call_response = _tools_call_response({"version": "v2.3.1", "status": "deployed"})
    mock_post = _make_mock_post(
        _tools_list_response(SAMPLE_TOOLS_V1),
        call_response,
    )

    try:
        with patch("agenttel_server.mcp.external_agent.httpx.AsyncClient") as MockClient:
            instance = AsyncMock()
            instance.post = mock_post
            instance.stream = _stream_from(instance.post)
            instance.__aenter__ = AsyncMock(return_value=instance)
            instance.__aexit__ = AsyncMock(return_value=False)
            MockClient.return_value = instance

            await connector.connect(server)

        # Now call the proxy tool through capability_registry
        context = ToolCallContext(tenant_id="default", caller_agent_id="test")

        with patch("agenttel_server.mcp.external_agent.httpx.AsyncClient") as MockClient2:
            instance2 = AsyncMock()
            instance2.post = mock_post
            instance2.stream = _stream_from(instance2.post)
            instance2.__aenter__ = AsyncMock(return_value=instance2)
            instance2.__aexit__ = AsyncMock(return_value=False)
            MockClient2.return_value = instance2

            result = await capability_registry.call_tool(
                agent_id=agent_id,
                tool_name="get_deploy_status",
                params={"env": "production"},
                context=context,
            )

        assert result.success is True
        assert result.data["version"] == "v2.3.1"
        assert result.data["status"] == "deployed"

    finally:
        _cleanup(agent_id)


@pytest.mark.asyncio
async def test_disconnect_unregisters() -> None:
    """disconnect() removes all tools for the server from capability_registry."""
    connector = ExternalAgentConnector()
    server = _make_server()
    agent_id = f"external:{server.name}"

    mock_post = _make_mock_post(_tools_list_response(SAMPLE_TOOLS_V1))

    try:
        with patch("agenttel_server.mcp.external_agent.httpx.AsyncClient") as MockClient:
            instance = AsyncMock()
            instance.post = mock_post
            instance.stream = _stream_from(instance.post)
            instance.__aenter__ = AsyncMock(return_value=instance)
            instance.__aexit__ = AsyncMock(return_value=False)
            MockClient.return_value = instance

            await connector.connect(server)

        # Verify tools are registered
        assert len(capability_registry.get_tools(agent_id, tenant_id="default")) == 2

        # Disconnect
        await connector.disconnect(server.name, server.tenant_id)

        # Verify tools are gone
        assert len(capability_registry.get_tools(agent_id, tenant_id="default")) == 0

        # Verify server is removed from connector
        assert connector.get_server(server.name, server.tenant_id) is None

    finally:
        _cleanup(agent_id)


@pytest.mark.asyncio
async def test_connect_failure_sets_error_status() -> None:
    """When the external server returns HTTP 500, connect() sets status to ERROR
    and re-raises the exception."""
    connector = ExternalAgentConnector()
    server = _make_server()
    agent_id = f"external:{server.name}"

    async def _mock_post_500(url: str, **kwargs: Any) -> httpx.Response:
        resp = httpx.Response(500, text="Internal Server Error")
        resp.request = httpx.Request("POST", url)
        return resp

    try:
        with patch("agenttel_server.mcp.external_agent.httpx.AsyncClient") as MockClient:
            instance = AsyncMock()
            instance.post = AsyncMock(side_effect=_mock_post_500)
            instance.stream = _stream_from(instance.post)
            instance.__aenter__ = AsyncMock(return_value=instance)
            instance.__aexit__ = AsyncMock(return_value=False)
            MockClient.return_value = instance

            with pytest.raises(Exception):
                await connector.connect(server)

            # A first try keeps nothing, so the name can be tried again.
            assert connector.get_server(server.name, server.tenant_id) is None

            # One that has connected stays, with ERROR status.
            connector._servers[(server.tenant_id, server.name)] = server
            with pytest.raises(Exception):
                await connector.connect(server)

        stored = connector.get_server(server.name, server.tenant_id)
        assert stored is not None
        assert stored.status == ExternalMcpServerStatus.ERROR
        assert stored.last_error is not None

    finally:
        _cleanup(agent_id)


@pytest.mark.asyncio
async def test_list_servers() -> None:
    """list_servers() returns all connected servers."""
    connector = ExternalAgentConnector()
    server1 = _make_server("server_a")
    server2 = _make_server("server_b")
    server2.url = "http://server-b.example.com/mcp"

    mock_post = _make_mock_post(_tools_list_response(SAMPLE_TOOLS_V1))

    agent_ids = [f"external:{s.name}" for s in [server1, server2]]

    try:
        with patch("agenttel_server.mcp.external_agent.httpx.AsyncClient") as MockClient:
            instance = AsyncMock()
            instance.post = mock_post
            instance.stream = _stream_from(instance.post)
            instance.__aenter__ = AsyncMock(return_value=instance)
            instance.__aexit__ = AsyncMock(return_value=False)
            MockClient.return_value = instance

            await connector.connect(server1)
            await connector.connect(server2)

        servers = connector.list_servers("default")
        assert len(servers) == 2
        server_names = [s.name for s in servers]
        assert "server_a" in server_names
        assert "server_b" in server_names

    finally:
        for aid in agent_ids:
            _cleanup(aid)


@pytest.mark.asyncio
async def test_rediscover_detects_schema_change(caplog: pytest.LogCaptureFixture) -> None:
    """rediscover() detects version and schema changes in external tools
    and logs warnings."""
    connector = ExternalAgentConnector()
    server = _make_server()
    agent_id = f"external:{server.name}"

    # Phase 1: initial connect with v1 tools
    mock_post_v1 = _make_mock_post(_tools_list_response(SAMPLE_TOOLS_V1))

    try:
        with patch("agenttel_server.mcp.external_agent.httpx.AsyncClient") as MockClient:
            instance = AsyncMock()
            instance.post = mock_post_v1
            instance.stream = _stream_from(instance.post)
            instance.__aenter__ = AsyncMock(return_value=instance)
            instance.__aexit__ = AsyncMock(return_value=False)
            MockClient.return_value = instance

            await connector.connect(server)

        # Verify v1 tools
        registered_v1 = capability_registry.get_tools(agent_id, tenant_id="default")
        assert len(registered_v1) == 2

        # Phase 2: rediscover with v2 tools (version + schema change)
        mock_post_v2 = _make_mock_post(_tools_list_response(SAMPLE_TOOLS_V2))

        with caplog.at_level(logging.WARNING, logger="agenttel_server.mcp.external_agent"):
            with patch("agenttel_server.mcp.external_agent.httpx.AsyncClient") as MockClient:
                instance = AsyncMock()
                instance.post = mock_post_v2
                instance.stream = _stream_from(instance.post)
                instance.__aenter__ = AsyncMock(return_value=instance)
                instance.__aexit__ = AsyncMock(return_value=False)
                MockClient.return_value = instance

                new_schemas = await connector.rediscover(server.name, server.tenant_id)

        # Verify new tools discovered
        assert len(new_schemas) == 2

        # Verify warnings were logged for version and schema changes
        warning_messages = [r.message for r in caplog.records if r.levelno >= logging.WARNING]
        version_warnings = [m for m in warning_messages if "Version change" in m]
        schema_warnings = [m for m in warning_messages if "Schema change" in m]

        assert len(version_warnings) >= 1, f"Expected version change warning, got: {warning_messages}"
        assert "1.0.0" in version_warnings[0] and "2.0.0" in version_warnings[0]

        assert len(schema_warnings) >= 1, f"Expected schema change warning, got: {warning_messages}"
        assert "get_deploy_status" in schema_warnings[0]

    finally:
        _cleanup(agent_id)
