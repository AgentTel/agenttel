"""The alert history's rows: one change of one alert (platform/storage/repositories/alert_history.py)."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field, field_validator


class AlertChange(str, Enum):
    """What happened to an alert."""

    FIRED = "fired"
    UPDATED = "updated"
    CLEARED = "cleared"


class AlertHistoryEntry(BaseModel):
    """One change of one alert, or a notice of it on one channel.

    ``source`` is the agent that raised the alert (its agent id) and ``alert_key`` the alert within that source.
    ``channel`` is '' for the change itself, or a channel id (or ``in_app``) for a notice of it there.
    ``changed_at`` is when the change happened; it must carry a time zone and is kept in UTC. ``id``, ``cycle_id``
    and ``recorded_at`` are set by storage and read back: on a write they're ignored.
    """

    source: str = Field(min_length=1)
    alert_key: str = Field(min_length=1)
    change: AlertChange
    channel: str = ""
    service: str = ""
    severity: str = ""
    details: dict[str, Any] = Field(default_factory=dict)
    changed_at: datetime
    id: str = ""
    cycle_id: str | None = None
    recorded_at: datetime | None = None

    @field_validator("changed_at", "recorded_at")
    @classmethod
    def _utc(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("needs a time zone")
        return value.astimezone(timezone.utc)
