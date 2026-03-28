"""Notification models."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal, Optional

from pydantic import BaseModel, Field


class NotificationChannel(BaseModel):
    """A configured notification channel (slack, pagerduty, email, webhook)."""

    id: str
    name: str = ""
    channel_type: str  # "slack", "pagerduty", "email", "webhook"
    enabled: bool = True
    config: dict = Field(default_factory=dict)
    last_test_status: Optional[str] = None
    last_test_at: Optional[str] = None
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


class CreateNotificationChannelRequest(BaseModel):
    name: str
    channel_type: Literal["slack", "pagerduty", "email", "webhook"]
    config: dict


class NotificationRoutingRule(BaseModel):
    id: str
    severity: Optional[Literal["critical", "high", "medium", "low"]] = None
    service_name: Optional[str] = None
    channel_ids: list[str] = Field(default_factory=list)
    channel_names: list[str] = Field(default_factory=list)
    escalation_minutes: Optional[int] = None


class CreateNotificationRoutingRequest(BaseModel):
    severity: Optional[Literal["critical", "high", "medium", "low"]] = None
    service_name: Optional[str] = None
    channel_ids: list[str]
    escalation_minutes: Optional[int] = None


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
    latency_ms: Optional[int] = None
    error: Optional[str] = None
    payload: dict = Field(default_factory=dict)
    timestamp: str = ""
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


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
    auth_token: Optional[str] = None
    retry_count: int = 3
    timeout_seconds: int = 30
