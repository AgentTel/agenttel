"""Backward-compatible shim — use app.platform.task_queue instead."""

from app.platform.task_queue import *  # noqa: F401,F403
from app.platform.task_queue import task_queue  # noqa: F401
