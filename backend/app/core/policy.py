"""Backward-compatible shim — use app.platform.policy instead."""

from app.platform.policy import *  # noqa: F401,F403
from app.platform.policy import policy_engine  # noqa: F401
