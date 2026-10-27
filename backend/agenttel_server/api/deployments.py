"""Deploys: what changed, for the agents to correlate burn with (#219).

    POST /api/deployments {service, version, environment?, deployed_at?}
        ──▶ deployments table (source "api") ──▶ deploy.detected ──▶ the agents
    GET  /api/deployments?service=&from=&to=&limit=    newest first, every source

Ingest records deploys too, when a service runs a service.version it hadn't run
before (platform/deployments.py). A pipeline records a deploy with an operator's
login or API key, or with the ingest key it sends telemetry with.

    from / to ──▶ ISO 8601, now, now-<n>m, now-<n>h, now-<n>d
    default ────▶ the last 7 days; a range covers at most 90 days
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.security import HTTPAuthorizationCredentials

from agenttel_server.api.response_models import DeploymentDetailResponse, DeploymentListResponse
from agenttel_server.auth.dependencies import get_current_user, security
from agenttel_server.auth.models import ROLE_RANK, Role
from agenttel_server.data.storage import storage
from agenttel_server.middleware.ingest_auth import verify_ingest_api_key
from agenttel_server.models.deployment import DeploymentCreate
from agenttel_server.platform.deployments import record_deployment

router = APIRouter()

# A deploy may be stamped this far ahead of the server's clock (a pipeline's clock
# runs a little fast), and the default list reaches as far.
FUTURE_TOLERANCE = timedelta(minutes=5)
DEFAULT_RANGE = timedelta(days=7)
MAX_RANGE = timedelta(days=90)

# The time grammar of platform/time_range.py; use that module once it's on main.
_RELATIVE = re.compile(r"^now(?:-(\d+)([mhd]))?$")
_UNITS = {"m": "minutes", "h": "hours", "d": "days"}


def parse_time(value: str, now: datetime) -> datetime:
    """``now``, ``now-<n><m|h|d>`` or an ISO 8601 time (naive means UTC). Raises ValueError."""
    text = value.strip()
    relative = _RELATIVE.match(text)
    if relative:
        amount, unit = relative.groups()
        return now if amount is None else now - timedelta(**{_UNITS[unit]: int(amount)})
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(
            f"{value!r} is not a time: use ISO 8601 or now, now-15m, now-1h, now-7d",
        ) from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _range(from_: str | None, to: str | None, now: datetime) -> tuple[datetime, datetime]:
    """[start, end] a list asks for. Raises HTTP 422 for a range it can't answer."""
    try:
        end = parse_time(to, now) if to is not None else now + FUTURE_TOLERANCE
        start = parse_time(from_, now) if from_ is not None else end - DEFAULT_RANGE
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    if start >= end:
        raise HTTPException(status_code=422, detail="from must be before to")
    if end - start > MAX_RANGE:
        raise HTTPException(status_code=422, detail="a range covers at most 90 days")
    return start, end


async def _deploy_recorder(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
    x_api_key: str | None = Header(None),
    x_agenttel_api_key: str | None = Header(None, alias="X-AgentTel-API-Key"),
) -> None:
    """An operator or admin (login or API key), or an ingest key: the one a
    pipeline's services send telemetry with. Either sets the tenant."""
    if x_agenttel_api_key and credentials is None and not x_api_key:
        await verify_ingest_api_key(x_agenttel_api_key, request)
        return
    user = await get_current_user(credentials, x_api_key)
    if ROLE_RANK[user.role] < ROLE_RANK[Role.OPERATOR]:
        raise HTTPException(status_code=403, detail="Requires role: operator, admin")


@router.get(
    "",
    summary="List deploys",
    description="Deploys, newest first: posted to this API (source `api`), or noticed at "
    "ingest when a service ran a version it hadn't run before (`detected` from spans' "
    "`service.version`, `log` from an AgentTel deploy log). `from` and `to` take ISO 8601 "
    "or `now`, `now-30m`, `now-6h`, `now-7d`; the default is the last 7 days, and a range "
    "covers at most 90 days.",
    response_model=DeploymentListResponse,
    dependencies=[Depends(get_current_user)],
)
async def list_deployments(
    service: str | None = Query(None, description="Only this service's deploys"),
    from_: str | None = Query(None, alias="from", description="Start: ISO 8601 or now-<n><m|h|d>"),
    to: str | None = Query(None, description="End: ISO 8601, now or now-<n><m|h|d>"),
    limit: int = Query(100, ge=1, le=500),
) -> dict:
    start, end = _range(from_, to, datetime.now(timezone.utc))
    deployments = await storage.list_deployments(start=start, end=end, service=service, limit=limit)
    return {"data": [d.model_dump(mode="json") for d in deployments], "error": None}


@router.post(
    "",
    status_code=201,
    summary="Record a deploy",
    description="Record that a version of a service was deployed, typically from a CI/CD "
    "pipeline. `deployed_at` defaults to now and may be at most 5 minutes ahead; "
    "`previous_version` is the service's last recorded version. The agents hear of it "
    "(`deploy.detected`), so the Error Budget agent can tell whether it raised the burn. "
    "Operators and admins, or an ingest key (`X-AgentTel-API-Key`).",
    response_model=DeploymentDetailResponse,
    dependencies=[Depends(_deploy_recorder)],
)
async def create_deployment(body: DeploymentCreate) -> dict:
    now = datetime.now(timezone.utc)
    deployed_at = body.deployed_at.astimezone(timezone.utc) if body.deployed_at else now
    if deployed_at > now + FUTURE_TOLERANCE:
        raise HTTPException(status_code=422, detail="deployed_at is more than 5 minutes in the future")
    deployment = await record_deployment(
        body.service, body.version, deployed_at, environment=body.environment,
    )
    return {"data": deployment.model_dump(mode="json"), "error": None}
