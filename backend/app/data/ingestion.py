"""Backward-compatible shim — use app.platform.telemetry.ingestion instead."""

from app.platform.telemetry.ingestion import *  # noqa: F401,F403
from app.platform.telemetry.ingestion import telemetry_ingestion  # noqa: F401
