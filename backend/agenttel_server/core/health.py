"""Backward-compatible shim — use agenttel_server.platform.health instead."""

from agenttel_server.platform.health import *  # noqa: F401,F403
from agenttel_server.platform.health import (  # noqa: F401
    _status_from_score,
    health_scorer,
)
