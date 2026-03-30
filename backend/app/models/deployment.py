"""Deployment event models for CI/CD correlation."""

from __future__ import annotations

from datetime import datetime, timezone

from pydantic import BaseModel, Field


class Deployment(BaseModel):
    """A deployment event for correlating incidents with code changes."""

    id: str
    service_name: str
    version: str
    deployed_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    deployed_by: str = "ci/cd"  # "ci/cd", username, or "agent"
    commit_sha: str | None = None
    description: str | None = None
    rollback_of: str | None = None  # ID of deployment this rolled back
    tenant_id: str = "default"


class DeploymentCreate(BaseModel):
    """Request body for creating a deployment event."""

    service_name: str
    version: str
    deployed_by: str = "ci/cd"
    commit_sha: str | None = None
    description: str | None = None
    rollback_of: str | None = None
