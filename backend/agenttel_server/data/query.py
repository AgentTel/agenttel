"""Backward-compatible shim — use agenttel_server.platform.telemetry.query instead."""

from agenttel_server.platform.telemetry.query import *  # noqa: F401,F403
from agenttel_server.platform.telemetry.query import query_engine  # noqa: F401
