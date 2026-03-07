"""Service and operation models."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


class Operation(BaseModel):
    """A single API operation discovered from telemetry."""

    name: str  # e.g. "POST /api/payments"
    service_name: str
    latency_p50_ms: float = 0.0
    latency_p99_ms: float = 0.0
    error_rate: float = 0.0  # 0.0 to 1.0
    throughput_rpm: float = 0.0
    last_seen: datetime | None = None

    # Decision attributes (from agenttel.decision.*)
    retryable: bool = False
    idempotent: bool = False
    fallback_available: bool = False
    escalation_level: str = "standard"
    runbook_url: str | None = None


class Dependency(BaseModel):
    """A dependency relationship between services."""

    source: str  # calling service
    target: str  # called service
    operation: str | None = None  # specific operation if known
    avg_latency_ms: float = 0.0
    error_rate: float = 0.0


class Service(BaseModel):
    """A discovered service with its operations and dependencies."""

    name: str
    tier: str = "standard"  # "critical", "standard", "background"
    operations: list[Operation] = Field(default_factory=list)
    dependencies: list[Dependency] = Field(default_factory=list)
    first_seen: datetime | None = None
    last_seen: datetime | None = None
    metadata: dict[str, str] = Field(default_factory=dict)

    # Organization attributes (from agenttel.topology.*)
    team: str | None = None
    domain: str | None = None
