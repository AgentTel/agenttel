"""Backward-compatible shim — use agenttel_server.platform.telemetry.ingestion instead."""

from agenttel_server.platform.telemetry.ingestion import *  # noqa: F401,F403
from agenttel_server.platform.telemetry.ingestion import telemetry_ingestion  # noqa: F401
