"""Notification models."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, Field, PrivateAttr


class NotificationChannel(BaseModel):
    """A configured notification channel (slack, pagerduty, email, webhook)."""

    id: str
    name: str = ""
    channel_type: str  # "slack", "pagerduty", "email", "webhook"
    enabled: bool = True
    config: dict = Field(default_factory=dict)
    # The last Test: whether it was delivered, and when (ISO-8601, UTC). Set only by the Test.
    last_test_status: Literal["delivered", "failed"] | None = None
    last_test_at: str | None = None
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


class CreateNotificationChannelRequest(BaseModel):
    name: str
    channel_type: Literal["slack", "pagerduty", "email", "webhook"]
    config: dict


# The inbox's kinds and severities (frontend NotificationInboxItem mirrors these).
InboxEventType = Literal["incident", "approval", "slo_alert", "agent_action", "agent_error", "system"]
InboxSeverity = Literal["critical", "high", "medium", "low", "info"]


class NotificationRecord(BaseModel):
    """A persisted notification delivery record."""

    id: str
    alert_rule_id: str = ""
    alert_rule_name: str = ""
    channel_id: str = ""
    channel_name: str = ""
    channel_type: str = ""
    recipient: str = ""
    subject: str = ""
    body: str = ""
    status: str = "pending"  # "pending", "delivered", "failed"
    latency_ms: int | None = None
    error: str | None = None
    payload: dict = Field(default_factory=dict)
    timestamp: str = ""
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    # For the in-app inbox: what it's about, how urgent, and where it leads.
    event_type: InboxEventType = "system"
    severity: InboxSeverity = "info"
    link: str = ""  # an app path, e.g. /slos/{id}
    note: str | None = None  # what a sent record leaves unsaid: an address left out, for one
    # True when it had channels to try and none delivered. One of two failing still reached people, so it stays False. Not stored.
    _reached_nobody: bool = PrivateAttr(default=False)

    @property
    def reached_nobody(self) -> bool:
        return self._reached_nobody

    @reached_nobody.setter
    def reached_nobody(self, value: bool) -> None:
        self._reached_nobody = value


class SlackChannelConfig(BaseModel):
    webhook_url: str
    channel_name: str
    mention_on_critical: bool = True


class PagerDutyChannelConfig(BaseModel):
    integration_key: str
    service_name: str
    severity_mapping: dict = Field(default_factory=dict)


class EmailChannelConfig(BaseModel):
    recipients: list[str]
    digest_mode: bool = False
    digest_hour: int = 9


class WebhookChannelConfig(BaseModel):
    url: str
    method: Literal["POST", "PUT", "PATCH"] = "POST"
    headers: dict = Field(default_factory=dict)
    auth_type: Literal["none", "bearer", "basic", "hmac"] = "none"
    auth_token: str | None = None
    retry_count: int = 3
    timeout_seconds: int = 30
