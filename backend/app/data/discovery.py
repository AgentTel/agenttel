"""Backward-compatible shim — use app.platform.telemetry.discovery instead."""

from app.platform.telemetry.discovery import *  # noqa: F401,F403
from app.platform.telemetry.discovery import service_discovery  # noqa: F401
