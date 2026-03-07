"""SLO models."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum

from pydantic import BaseModel, Field


class SloType(str, Enum):
    AVAILABILITY = "availability"
    LATENCY = "latency"


class SloDefinition(BaseModel):
    """An SLO definition."""

    id: str
    name: str
    service_name: str
    operation_name: str | None = None  # None = service-wide
    slo_type: SloType
    target: float  # e.g. 0.999 for 99.9%
    window_days: int = 30
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    created_by: str = "manual"  # "manual" or agent id


class SloBudget(BaseModel):
    """Current SLO budget state."""

    slo_id: str
    budget_remaining: float  # 0.0 to 1.0
    burn_rate: float  # 1.0 = nominal, >1 = burning fast
    budget_minutes_remaining: float = 0.0
    computed_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class SloProposal(BaseModel):
    """An SLO proposed by an agent, awaiting approval."""

    id: str
    agent_id: str
    service_name: str
    operation_name: str
    slo_type: SloType
    proposed_target: float
    reasoning: str  # agent's explanation
    observed_baseline: float  # what the agent measured
    headroom_pct: float  # buffer between baseline and target
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    status: str = "pending"  # "pending", "approved", "rejected"
