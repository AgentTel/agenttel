"""Backward-compatible shim — use agenttel_server.platform.notifications instead."""

from agenttel_server.platform.notifications import *  # noqa: F401,F403
from agenttel_server.platform.notifications import notification_service  # noqa: F401
