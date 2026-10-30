"""MCP startup: reconnect to external MCP servers on app boot.

Reads mcp_servers_config_path (JSON file) and connects to each server.
Never crashes on failure -- logs and continues.

These servers are the operator's own, so they may be internal: their addresses aren't checked
against MCP_ALLOWED_PRIVATE_DESTINATIONS, which is for what tenants register.

Config file format (mcp_servers.json):
{
    "servers": [
        {"name": "ci-cd", "url": "http://cicd.internal:8091/mcp", "auth_token": "..."},
        {"name": "deploy-tracker", "url": "http://deploy.internal:8091/mcp"}
    ]
}
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from agenttel_server.config import settings
from agenttel_server.mcp.external_agent import external_agent_connector, failure_summary
from agenttel_server.mcp.models import ExternalMcpServer

logger = logging.getLogger(__name__)


async def reconnect_external_mcp_servers() -> None:
    """Read config and reconnect to all external MCP servers.

    Called during app startup. Failures are logged, not raised.
    """
    config_path = settings.mcp_servers_config_path
    if not config_path:
        logger.debug(
            "No mcp_servers_config_path set — skipping external MCP reconnection",
        )
        return

    path = Path(config_path)
    if not path.exists():
        logger.warning("MCP servers config file not found: %s", config_path)
        return

    try:
        with open(path) as f:
            config = json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        logger.error("Failed to read MCP servers config: %s", e)
        return

    servers = config.get("servers", [])
    if not servers:
        logger.info("No external MCP servers configured")
        return

    logger.info("Reconnecting to %d external MCP server(s)...", len(servers))

    connected = 0
    for server_config in servers:
        server = ExternalMcpServer(
            name=server_config["name"],
            url=server_config["url"],
            auth_token=server_config.get("auth_token", ""),
            tenant_id=server_config.get("tenant_id", "default"),
            operator_configured=True,
        )

        try:
            tools = await external_agent_connector.connect(server)
            connected += 1
            logger.info(
                "Reconnected to '%s' — %d tools discovered",
                server.name, len(tools),
            )
        except Exception as e:
            logger.error(
                "Failed to reconnect to '%s': %s — will retry on next health check",
                server.name, failure_summary(e),
            )

    logger.info(
        "External MCP startup complete: %d/%d servers connected",
        connected, len(servers),
    )
