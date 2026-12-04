"""Pydantic response models for API endpoints.

Provides typed response envelopes for all API endpoints that previously
used ``response_model=dict``. Models are organized by API domain.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, Union

from pydantic import BaseModel, Field

from agenttel_server.models.metrics import TimeseriesMeta

# ---------------------------------------------------------------------------
# Shared timestamp aliases
# ---------------------------------------------------------------------------
Timestamp = Union[datetime, str]  # noqa: UP007
OptionalTimestamp = Union[datetime, str, None]  # noqa: UP007


# ---------------------------------------------------------------------------
# Generic envelopes
# ---------------------------------------------------------------------------

class ApiEnvelope(BaseModel):
    """Standard API response envelope wrapping arbitrary data."""
    data: Any
    error: str | None = None


# ---------------------------------------------------------------------------
# Feed
# ---------------------------------------------------------------------------

class FeedCardItem(BaseModel):
    id: str
    type: str
    severity: str = "info"
    agent: str = ""
    headline: str = ""

    class Config:
        extra = "allow"


class FeedSnapshot(BaseModel):
    avg_health_score: float = 0.0  # mean of the services' health scores, 0-100
    grade: str = "F"
    total_services: int = 0
    healthy: int = 0
    degraded: int = 0
    critical: int = 0
    active_incidents: int = 0
    active_slos: int = 0
    pending_approvals: int = 0
    agents_running: int = 0
    agents_total: int = 0
    briefing_summary: str | None = None

    class Config:
        extra = "allow"


class CoverageGapItem(BaseModel):
    service_name: str
    tier: str = "standard"
    has_any_slo: bool = False
    uncovered_operations: list[str] = Field(default_factory=list)
    total_operations: int = 0
    link: str = ""


class FeedData(BaseModel):
    needsDecision: list[dict] = Field(default_factory=list)
    worthReviewing: list[dict] = Field(default_factory=list)
    handledForYou: list[dict] = Field(default_factory=list)
    snapshot: FeedSnapshot = Field(default_factory=FeedSnapshot)
    coverageGaps: list[dict] = Field(default_factory=list)


class FeedResponse(BaseModel):
    data: FeedData
    error: str | None = None


# ---------------------------------------------------------------------------
# Deployments
# ---------------------------------------------------------------------------

class DeploymentItem(BaseModel):
    """One deploy (models.deployment.Deployment as the API returns it)."""

    id: str
    service: str
    version: str
    previous_version: str | None = None
    environment: str | None = None
    deployed_at: datetime
    source: Literal["api", "detected", "log"]


class DeploymentListResponse(BaseModel):
    data: list[DeploymentItem] = Field(default_factory=list)
    error: str | None = None


class DeploymentDetailResponse(BaseModel):
    data: DeploymentItem
    error: str | None = None


# ---------------------------------------------------------------------------
# Traces
# ---------------------------------------------------------------------------

class TraceSummaryItem(BaseModel):
    trace_id: str
    start_time: str | None = None
    end_time: str | None = None
    span_count: int = 0
    root_duration_ms: float = 0.0
    services: Any = None
    has_error: int = 0
    call_chain: list[str] = Field(default_factory=list)
    root_cause_service: str | None = None

    class Config:
        extra = "allow"


class TraceListResponse(BaseModel):
    data: list[dict] = Field(default_factory=list)
    error: str | None = None


class SpanDetailData(BaseModel):
    span_id: str | None = None
    trace_id: str | None = None
    parent_span_id: str | None = None
    service_name: str | None = None
    operation_name: str | None = None
    span_kind: str | None = None
    status_code: int = 0
    start_time: str | None = None
    end_time: str | None = None
    duration_ms: float = 0.0
    self_time_ms: float = 0.0
    child_time_ms: float = 0.0
    attributes: dict = Field(default_factory=dict)
    events: list[dict] = Field(default_factory=list)
    resource_attributes: dict = Field(default_factory=dict)
    links: list[dict] = Field(default_factory=list)

    class Config:
        extra = "allow"


class SpanDetailResponse(BaseModel):
    data: dict | None = None
    error: str | None = None


class TraceDetailData(BaseModel):
    trace_id: str
    spans: list[dict] = Field(default_factory=list)
    summary: dict = Field(default_factory=dict)


class TraceDetailResponse(BaseModel):
    data: dict | None = None
    error: str | None = None


# ---------------------------------------------------------------------------
# LLM Usage
# ---------------------------------------------------------------------------

class LlmUsageRecord(BaseModel):
    id: str | None = None
    agent_id: str | None = None
    action_type: str | None = None
    model: str | None = None
    provider: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float = 0.0
    latency_ms: float = 0.0
    success: bool = True
    created_at: str | None = None

    class Config:
        extra = "allow"


class LlmUsageListResponse(BaseModel):
    data: list[dict] = Field(default_factory=list)
    error: str | None = None


class LlmUsageSummaryResponse(BaseModel):
    data: dict = Field(default_factory=dict)
    error: str | None = None


class LlmCostByAgentResponse(BaseModel):
    data: list[dict] = Field(default_factory=list)
    error: str | None = None


class LlmCostByModelResponse(BaseModel):
    data: list[dict] = Field(default_factory=list)
    error: str | None = None


class LlmDailyCostResponse(BaseModel):
    data: list[dict] = Field(default_factory=list)
    error: str | None = None


class LlmBudgetData(BaseModel):
    monthly_budget_usd: float = 0.0
    alert_threshold_pct: float = 80.0
    hard_limit: bool = False
    current_month_spend_usd: float = 0.0

    class Config:
        extra = "allow"


class LlmBudgetResponse(BaseModel):
    data: dict = Field(default_factory=dict)
    error: str | None = None


class LlmCostByServiceResponse(BaseModel):
    data: list[dict] = Field(default_factory=list)
    error: str | None = None


class LlmRecommendationsResponse(BaseModel):
    data: list[dict] = Field(default_factory=list)
    error: str | None = None


class LlmOptimizationResponse(BaseModel):
    data: dict = Field(default_factory=dict)
    error: str | None = None


# ---------------------------------------------------------------------------
# Data Sources
# ---------------------------------------------------------------------------

class DataSourceListResponse(BaseModel):
    data: list[dict] = Field(default_factory=list)
    error: str | None = None


class DataSourceCreateResponse(BaseModel):
    data: dict = Field(default_factory=dict)
    error: str | None = None


class DataSourceUsageResponse(BaseModel):
    data: dict | None = None
    error: str | None = None


class DataSourceRotateResponse(BaseModel):
    data: dict = Field(default_factory=dict)
    error: str | None = None


class DataSourceRevokeResponse(BaseModel):
    data: dict = Field(default_factory=dict)
    error: str | None = None


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

class LLMConfigResponse(BaseModel):
    data: dict = Field(default_factory=dict)
    error: str | None = None


class LLMTestResponse(BaseModel):
    data: dict = Field(default_factory=dict)
    error: str | None = None


class BusinessValueResponse(BaseModel):
    data: dict = Field(default_factory=dict)
    error: str | None = None


class PreferencesResponse(BaseModel):
    data: dict = Field(default_factory=dict)
    error: str | None = None


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------

class HealthScoreItem(BaseModel):
    service_name: str
    overall_score: float = 0.0
    status: str = "healthy"
    computed_at: str | None = None

    class Config:
        extra = "allow"


class HealthScoresResponse(BaseModel):
    data: list[dict] = Field(default_factory=list)
    error: str | None = None


class HealthScoreDetailResponse(BaseModel):
    data: dict | None = None
    error: str | None = None


class HealthSummaryData(BaseModel):
    total_services: int = 0
    average_score: float = 0.0
    status_counts: dict = Field(default_factory=dict)
    worst_services: list[dict] = Field(default_factory=list)
    best_services: list[dict] = Field(default_factory=list)


class HealthSummaryResponse(BaseModel):
    data: HealthSummaryData = Field(default_factory=HealthSummaryData)
    error: str | None = None


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------

class MetricsSummaryResponse(BaseModel):
    data: dict = Field(default_factory=dict)
    error: str | None = None


class TimeseriesResponse(BaseModel):
    data: list[dict] = Field(default_factory=list)
    error: str | None = None
    meta: TimeseriesMeta  # the plan the points were read with


class MetricsRollupResponse(BaseModel):
    data: dict = Field(default_factory=dict)
    error: str | None = None


class MetricsCurrentResponse(BaseModel):
    data: dict | None = None
    error: str | None = None


# ---------------------------------------------------------------------------
# Digest
# ---------------------------------------------------------------------------

class DigestSendResponse(BaseModel):
    data: dict = Field(default_factory=dict)
    error: str | None = None


class DigestPreviewData(BaseModel):
    subject: str = ""
    body_html: str = ""
    body_text: str = ""


class DigestPreviewResponse(BaseModel):
    data: DigestPreviewData = Field(default_factory=DigestPreviewData)
    error: str | None = None


# ---------------------------------------------------------------------------
# Service Readiness
# ---------------------------------------------------------------------------

class ServiceReadinessData(BaseModel):
    service_name: str
    readiness: float = 0.0
    has_slos: bool = False
    has_monitoring: bool = False
    has_alerts: bool = False
    has_telemetry: bool = False


class ServiceReadinessResponse(BaseModel):
    data: ServiceReadinessData
    error: str | None = None
