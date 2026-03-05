"""Backward-compatible shim — use app.platform.approval instead."""

from app.platform.approval import *  # noqa: F401,F403
from app.platform.approval import approval_workflow  # noqa: F401
