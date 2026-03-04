"""Backward-compatible shim — use app.platform.telemetry.query instead."""

from app.platform.telemetry.query import *  # noqa: F401,F403
from app.platform.telemetry.query import query_engine  # noqa: F401
