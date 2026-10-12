"""Backward-compatible shim — use agenttel_server.platform.task_queue instead."""

from agenttel_server.platform.task_queue import *  # noqa: F401,F403
from agenttel_server.platform.task_queue import task_queue  # noqa: F401
