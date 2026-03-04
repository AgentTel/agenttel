"""Backward-compatible shim — use app.platform.telemetry.mcp_client instead."""

from app.platform.telemetry.mcp_client import *  # noqa: F401,F403
from app.platform.telemetry.mcp_client import mcp_client  # noqa: F401
