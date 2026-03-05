"""Backward-compatible shim — use app.platform.audit instead."""

from app.platform.audit import *  # noqa: F401,F403
from app.platform.audit import audit_logger  # noqa: F401
