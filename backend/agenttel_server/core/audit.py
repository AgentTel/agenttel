"""Backward-compatible shim — use agenttel_server.platform.audit instead."""

from agenttel_server.platform.audit import *  # noqa: F401,F403
from agenttel_server.platform.audit import audit_logger  # noqa: F401
