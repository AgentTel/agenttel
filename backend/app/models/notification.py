"""Notification models."""

from __future__ import annotations

from datetime import datetime, timezone

from pydantic import BaseModel, Field


class NotificationChannel(BaseModel):
    """A configured notification channel (slack, email, webhook, in_app)."""

    id: str
    channel_type: str  # "slack", "email", "webhook", "in_app"
    enabled: bool = True
    config: dict = Field(default_factory=dict)
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


class NotificationRecord(BaseModel):
    """A persisted notification delivery record."""

    id: str
    channel_type: str
    recipient: str
    subject: str
    body: str
    status: str = "sent"  # "sent", "failed", "pending"
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
