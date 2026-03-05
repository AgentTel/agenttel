"""Backward-compatible shim — use app.platform.notifications instead."""

from app.platform.notifications import *  # noqa: F401,F403
from app.platform.notifications import notification_service  # noqa: F401
