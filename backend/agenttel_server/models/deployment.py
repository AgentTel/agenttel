"""Deploys and deploy freezes."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Annotated

from pydantic import AwareDatetime, BaseModel, StringConstraints

# A service name or version as a caller sends it: trimmed, not empty.
_Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]


class DeploymentSource(str, Enum):
    """How a deploy was recorded."""

    API = "api"  # POST /api/deployments (a CI/CD pipeline or a person)
    DETECTED = "detected"  # a span's service.version the service hadn't run before
    LOG = "log"  # an AgentTel deploy log (agenttel.deployment.info) naming a new version


class Deployment(BaseModel):
    """A deploy of one version of a service: what the agents correlate burn with."""

    id: str  # ULID
    service: str
    version: str
    previous_version: str | None = None  # the version it replaced, when known
    environment: str | None = None
    deployed_at: datetime
    source: DeploymentSource


class DeploymentCreate(BaseModel):
    """Body of POST /api/deployments."""

    service: _Name
    version: _Name
    environment: _Name | None = None
    # With a timezone, like other times the API takes; defaults to now.
    deployed_at: AwareDatetime | None = None


class DeployFreeze(BaseModel):
    """A deploy freeze on a service: a safety gate, kept with its history.

    Active while ``lifted_at`` is None; at most one active freeze per service.
    """

    id: str
    service_name: str
    reason: str = ""
    started_at: datetime
    started_by: str  # "error-budget-agent" for a budget's freeze, else whoever asked for it
    lifted_at: datetime | None = None
    lifted_by: str | None = None
    # Which set each SLO of the service counted (slo_id -> "served" | "all", #353) when the Error Budget
    # agent measured the budget it froze on. None: raised before that rule, or by a person, so measured
    # over every span. A lift resting on a change from this goes to a person.
    sli_sets: dict[str, str] | None = None
