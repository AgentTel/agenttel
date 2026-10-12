"""Backward-compatible shim — use agenttel_server.platform.telemetry.mcp_client instead."""

from agenttel_server.platform.telemetry.mcp_client import *  # noqa: F401,F403
from agenttel_server.platform.telemetry.mcp_client import mcp_client  # noqa: F401
