"""Backward-compatible shim — use agenttel_server.platform.telemetry.discovery instead."""

from agenttel_server.platform.telemetry.discovery import *  # noqa: F401,F403
from agenttel_server.platform.telemetry.discovery import service_discovery  # noqa: F401
