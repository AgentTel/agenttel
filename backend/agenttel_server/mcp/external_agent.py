"""Connector for external MCP servers.

Discovers tools from external MCP servers and registers them in capability_registry, for
that tenant's callers of ``POST /mcp``.

**Their tools are only for POST /mcp.** No built-in agent and no chat picks or runs one, not
even for the tenant that registered it: an operator calls one by name.

Flow:
1. Check the URL's destination (platform/destinations.py)
2. Connect, pinned to the checked address, and call tools/list to discover available tools
3. For each tool: create a proxy handler and register in capability_registry
4. Proxy handler checks again and makes tools/call to external server on invocation

A server belongs to the tenant that registered it: it is kept by (tenant, name), so two
tenants can use one name, and its tools are registered for that tenant alone. Its tools
say nothing about what they change, so they count as writes.

Where a server may be: a tenant's can't be a private or internal address unless the install
lists it in ``MCP_ALLOWED_PRIVATE_DESTINATIONS``, and no connection follows a redirect. A
server in the operator's ``mcp_servers_config_path`` file is the operator's own, so its
address isn't checked or pinned; it still follows no redirect.

What a failure says: a fixed sentence, and the log gets the error's type and any status. An
exception's text can hold the URL or its token, and a server's own error text is its own.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Optional

import httpx

from agenttel_server.agents.capabilities import capability_registry
from agenttel_server.config import settings
from agenttel_server.mcp.models import ExternalMcpServer, ExternalMcpServerStatus, McpToolSchema
from agenttel_server.models.capabilities import (
    EXTERNAL_AGENT_PREFIX,
    AgentTool,
    ToolCallContext,
    ToolFailedError,
    ToolSideEffect,
)
from agenttel_server.platform.destinations import (
    MCP_ALLOWLIST,
    DestinationRefusedError,
    check_url,
    delivery_client,
)

logger = logging.getLogger(__name__)

# The exception's own text can hold the URL, its token or an internal address: it goes to
# the log, and the listing says this.
_CONNECT_FAILED = "Couldn't connect to the server or read its tools"
SERVER_ANSWERED_ERROR = "The server answered with an error"
COULDNT_REACH = "Couldn't reach the server"


def _agent_id(server_name: str) -> str:
    return f"{EXTERNAL_AGENT_PREFIX}{server_name}"


def failure_summary(exc: BaseException) -> str:
    """What the log says about a failure: its type and any status, never its text, which can hold the URL or its token."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"{type(exc).__name__} {exc.response.status_code}"
    return type(exc).__name__


async def _post(url: str, token: str, *, operator_configured: bool, message: dict[str, Any]) -> Any:
    """One JSON-RPC request to a server, and its parsed answer.

    A tenant's server: the destination is checked, the connection pinned to a checked address.
    An operator's: neither. A redirect is an answer for both, and ``raise_for_status`` refuses it.
    """
    if operator_configured:
        client = httpx.AsyncClient(timeout=settings.mcp_external_timeout_seconds, follow_redirects=False)
    else:
        await check_url(url, MCP_ALLOWLIST)
        client = delivery_client(settings.mcp_external_timeout_seconds, MCP_ALLOWLIST)
    async with client:
        response = await client.post(url, json=message, headers=_auth_headers(token))
        response.raise_for_status()
        return response.json()


class ExternalAgentConnector:
    """Manages connections to external MCP servers."""

    def __init__(self) -> None:
        self._servers: dict[tuple[str, str], ExternalMcpServer] = {}

    async def connect(self, server: ExternalMcpServer) -> list[McpToolSchema]:
        """Connect to external MCP server and discover tools.

        Returns list of discovered tool schemas.
        Raises on connection failure (caller handles).
        """
        agent_id = _agent_id(server.name)
        discovered: list[McpToolSchema] = []

        try:
            body = await _post(
                server.url, server.auth_token, operator_configured=server.operator_configured,
                message={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )

            if "error" in body and body["error"] is not None:
                raise RuntimeError("The server's tools/list answered with an error")

            tools_data = body.get("result", {}).get("tools", [])
            discovered = [McpToolSchema(**t) for t in tools_data]

        except Exception as e:
            server.status = ExternalMcpServerStatus.ERROR
            server.last_error = _CONNECT_FAILED
            self._servers[(server.tenant_id, server.name)] = server
            logger.error(
                "Failed to connect to external MCP server '%s': %s",
                server.name, failure_summary(e),
            )
            raise

        # Register proxy tools in capability_registry
        agent_tools: list[AgentTool] = []
        for tool_schema in discovered:
            proxy_handler = _create_proxy_handler(
                server_url=server.url,
                server_auth_token=server.auth_token,
                tool_name=tool_schema.name,
                operator_configured=server.operator_configured,
            )
            input_model = _create_dynamic_input_model(
                tool_schema.name, tool_schema.input_schema,
            )
            output_model = _create_dynamic_output_model(tool_schema.name)

            agent_tools.append(AgentTool(
                name=tool_schema.name,
                description=tool_schema.description
                or f"External tool: {tool_schema.name}",
                input_schema=input_model,
                output_schema=output_model,
                handler=proxy_handler,
                when_to_use=f"External tool from {server.name}: "
                f"{tool_schema.description}",
                version=tool_schema.version,
                tags=["external", server.name],
                timeout_seconds=settings.mcp_external_timeout_seconds,
                side_effects=ToolSideEffect.WRITE,
            ))

        capability_registry.register_tools(agent_id, agent_tools, tenant_id=server.tenant_id)

        server.status = ExternalMcpServerStatus.CONNECTED
        server.tools_discovered = len(discovered)
        server.last_connected_at = datetime.now(timezone.utc)
        server.last_error = None
        self._servers[(server.tenant_id, server.name)] = server

        logger.info(
            "Connected to external MCP server '%s' — discovered %d tools: %s",
            server.name, len(discovered), [t.name for t in discovered],
        )
        return discovered

    async def disconnect(self, server_name: str, tenant_id: str) -> None:
        """Disconnect this tenant's external MCP server and unregister its tools."""
        capability_registry.unregister_tools(_agent_id(server_name), tenant_id=tenant_id)
        server = self._servers.pop((tenant_id, server_name), None)
        if server:
            server.status = ExternalMcpServerStatus.DISCONNECTED
        logger.info("Disconnected from external MCP server '%s'", server_name)

    async def rediscover(self, server_name: str, tenant_id: str) -> list[McpToolSchema]:
        """Re-discover tools from this tenant's already connected server.

        Detects version changes, schema changes, and removed tools.
        """
        server = self._servers.get((tenant_id, server_name))
        if not server:
            raise ValueError(f"Server '{server_name}' not registered")

        old_tools = capability_registry.get_tools(_agent_id(server_name), tenant_id=tenant_id)
        old_schemas = {t.name: t.to_mcp_schema() for t in old_tools}

        new_schemas = await self.connect(server)

        # Detect schema and version changes
        for schema in new_schemas:
            old_tool_schema = old_schemas.get(schema.name)
            if old_tool_schema is not None:
                old_version = old_tool_schema.get("version", "1.0.0")
                new_version = schema.version

                if old_version != new_version:
                    logger.warning(
                        "Version change for external tool '%s' on server '%s': "
                        "%s -> %s",
                        schema.name, server_name, old_version, new_version,
                    )

                # Compare structural schema changes (property names + required)
                # Avoids false positives from Pydantic metadata (title, etc.)
                old_input = old_tool_schema.get("inputSchema", {})
                new_input = schema.input_schema
                old_props = set(old_input.get("properties", {}).keys())
                new_props = set(new_input.get("properties", {}).keys())
                old_required = set(old_input.get("required", []))
                new_required = set(new_input.get("required", []))

                if old_props != new_props or old_required != new_required:
                    logger.warning(
                        "Schema change for external tool '%s' on server '%s': "
                        "inputSchema changed (version: %s -> %s). "
                        "Old properties: %s, New properties: %s",
                        schema.name, server_name,
                        old_version, new_version,
                        sorted(old_props),
                        sorted(new_props),
                    )

        # Detect removed tools
        new_tool_names = {s.name for s in new_schemas}
        for old_name in old_schemas:
            if old_name not in new_tool_names:
                logger.warning(
                    "Tool '%s' removed from external server '%s'",
                    old_name, server_name,
                )

        return new_schemas

    def list_servers(self, tenant_id: str) -> list[ExternalMcpServer]:
        """Return this tenant's registered external servers."""
        return [s for s in self._servers.values() if s.tenant_id == tenant_id]

    def get_server(self, name: str, tenant_id: str) -> ExternalMcpServer | None:
        """Return this tenant's server with this name."""
        return self._servers.get((tenant_id, name))


def _auth_headers(token: str) -> dict[str, str]:
    """Build auth headers for external MCP calls."""
    if token:
        return {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
    return {"Content-Type": "application/json"}


def _create_proxy_handler(
    server_url: str, server_auth_token: str, tool_name: str, *, operator_configured: bool = False,
) -> Any:
    """Create an async handler that proxies tool calls to external MCP server."""

    async def proxy_handler(
        validated_input: Any, context: ToolCallContext,
    ) -> Any:
        """Proxy tool call to external MCP server via JSON-RPC."""
        if hasattr(validated_input, "model_dump"):
            args = validated_input.model_dump()
        else:
            args = dict(validated_input) if validated_input else {}

        try:
            body = await _post(
                server_url, server_auth_token, operator_configured=operator_configured,
                message={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": tool_name,
                        "arguments": args,
                    },
                },
            )
        except (httpx.HTTPStatusError, ValueError) as exc:  # ValueError: an answer that isn't JSON
            logger.warning("External tool '%s' failed: %s", tool_name, failure_summary(exc))
            raise ToolFailedError(SERVER_ANSWERED_ERROR) from None
        except (httpx.HTTPError, DestinationRefusedError, OSError) as exc:
            logger.warning("External tool '%s' failed: %s", tool_name, failure_summary(exc))
            raise ToolFailedError(COULDNT_REACH) from None

        if not isinstance(body, dict) or body.get("error") is not None:
            logger.warning("External tool '%s' failed: the server's answer held an error", tool_name)
            raise ToolFailedError(SERVER_ANSWERED_ERROR)

        result = body.get("result", {})
        content = result.get("content", [])
        if content and content[0].get("type") == "text":
            try:
                return json.loads(content[0]["text"])
            except (json.JSONDecodeError, KeyError):
                return content[0].get("text", "")
        return result

    return proxy_handler


def _create_dynamic_input_model(
    tool_name: str, json_schema: dict[str, Any],
) -> type:
    """Create a Pydantic model from JSON Schema for external tool input.

    MVP: maps JSON Schema types to Python types. Falls back to permissive
    model for unknown schemas.
    """
    from pydantic import BaseModel, Field

    properties = json_schema.get("properties", {})
    required = set(json_schema.get("required", []))

    if not properties:
        model = type(
            f"External_{tool_name}_Input",
            (BaseModel,),
            {"__annotations__": {}, "model_config": {"extra": "allow"}},
        )
        return model

    _type_map = {
        "string": str,
        "integer": int,
        "number": float,
        "boolean": bool,
        "array": list,
        "object": dict,
    }

    annotations: dict[str, Any] = {}
    field_defs: dict[str, Any] = {}
    for prop_name, prop_schema in properties.items():
        prop_type = prop_schema.get("type", "string")
        python_type = _type_map.get(prop_type, Any)

        if prop_name in required:
            annotations[prop_name] = python_type
            field_defs[prop_name] = Field(...)
        else:
            annotations[prop_name] = Optional[python_type]  # noqa: UP045 — runtime expression, not annotation
            field_defs[prop_name] = Field(default=None)

    namespace: dict[str, Any] = {"__annotations__": annotations, **field_defs}
    model = type(f"External_{tool_name}_Input", (BaseModel,), namespace)
    return model


def _create_dynamic_output_model(tool_name: str) -> type:
    """Create a permissive output model for external tool results."""
    from pydantic import BaseModel

    return type(
        f"External_{tool_name}_Output",
        (BaseModel,),
        {"__annotations__": {}, "model_config": {"extra": "allow"}},
    )


# Singleton
external_agent_connector = ExternalAgentConnector()
