"""Client for AgentTel MCP servers running in instrumented services."""

from __future__ import annotations

import logging

import httpx

from agenttel_server.config import settings

logger = logging.getLogger(__name__)


class McpClient:
    """Connects to AgentTel MCP servers for live health, incident context, remediation.

    MVP: HTTP-based tool calls to AgentTel MCP server.
    Production: Proper MCP protocol client.
    """

    def __init__(self) -> None:
        self._base_url = settings.agenttel_mcp_url

    async def call_tool(self, tool_name: str, params: dict[str, object] | None = None) -> dict[str, object]:
        """Call an MCP tool on the AgentTel server."""
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.post(
                    f"{self._base_url}/mcp/tools/{tool_name}",
                    json=params or {},
                )
                response.raise_for_status()
                return response.json()
        except httpx.HTTPError as e:
            logger.warning("MCP call %s failed: %s", tool_name, e)
            return {"error": str(e)}

    async def get_service_health(self, service_name: str | None = None) -> dict[str, object]:
        return await self.call_tool("get_service_health", {"service_name": service_name})

    async def get_incident_context(self, operation_name: str) -> dict[str, object]:
        return await self.call_tool("get_incident_context", {"operation_name": operation_name})

    async def list_remediation_actions(self, operation_name: str) -> dict[str, object]:
        return await self.call_tool("list_remediation_actions", {"operation_name": operation_name})

    async def execute_remediation(
        self, operation_name: str, action_name: str
    ) -> dict[str, object]:
        return await self.call_tool(
            "execute_remediation",
            {"operation_name": operation_name, "action_name": action_name},
        )


# Singleton
mcp_client = McpClient()
