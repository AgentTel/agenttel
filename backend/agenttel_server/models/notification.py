"""Notification models."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, Field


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


class NotificationRoutingRule(BaseModel):
    id: str
    severity: Literal["critical", "high", "medium", "low"] | None = None
    service_name: str | None = None
    channel_ids: list[str] = Field(default_factory=list)
    channel_names: list[str] = Field(default_factory=list)
    escalation_minutes: int | None = None


class CreateNotificationRoutingRequest(BaseModel):
    severity: Literal["critical", "high", "medium", "low"] | None = None
    service_name: str | None = None
    channel_ids: list[str]
    escalation_minutes: int | None = None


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
