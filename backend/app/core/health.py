"""Backward-compatible shim — use app.platform.health instead."""

from app.platform.health import *  # noqa: F401,F403
from app.platform.health import (  # noqa: F401
    _status_from_score,
    health_scorer,
)
