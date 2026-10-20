"""Action executor interface: the base class and result types executors implement."""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from enum import Enum

from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)


class ExecutionStatus(str, Enum):
    SUCCESS = "success"
    FAILED = "failed"
    PARTIAL = "partial"
    SKIPPED = "skipped"
    DRY_RUN = "dry_run"


class ActionResult(BaseModel):
    """Result of executing an action."""

    execution_id: str
    action_id: str
    status: ExecutionStatus
    message: str
    started_at: str
    completed_at: str
    output: dict[str, object] = Field(default_factory=dict)
    rollback_available: bool = False


class DryRunResult(BaseModel):
    """Result of a dry-run evaluation."""

    action_id: str
    would_succeed: bool
    estimated_impact: str
    affected_resources: list[str]
    prerequisites_met: bool
    missing_prerequisites: list[str] = Field(default_factory=list)
    estimated_duration_seconds: float | None = None


class RollbackResult(BaseModel):
    """Result of rolling back an action."""

    execution_id: str
    action_id: str
    status: ExecutionStatus
    message: str
    rolled_back_at: str


class VerificationResult(BaseModel):
    """Result of verifying an action's outcome."""

    execution_id: str
    action_id: str
    verified: bool
    message: str
    metrics_before: dict[str, object] = Field(default_factory=dict)
    metrics_after: dict[str, object] = Field(default_factory=dict)
    verified_at: str


class ActionExecutor(ABC):
    """Abstract base class for action executors."""

    @abstractmethod
    async def execute(self, action_id: str, action_type: str, params: dict[str, object]) -> ActionResult:
        """Execute an action and return the result."""

    @abstractmethod
    async def dry_run(self, action_id: str, action_type: str, params: dict[str, object]) -> DryRunResult:
        """Evaluate what would happen without executing."""

    @abstractmethod
    async def rollback(self, execution_id: str, action_id: str) -> RollbackResult:
        """Roll back a previously executed action."""

    @abstractmethod
    async def verify(self, execution_id: str, action_id: str) -> VerificationResult:
        """Verify that an action produced the expected outcome."""
