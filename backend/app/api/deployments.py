"""Deployment event endpoints for CI/CD correlation.

GET  /api/deployments — list deployments with service/time filters
POST /api/deployments — record a deployment event (from CI/CD webhook)
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Query
from ulid import ULID

from app.api.response_models import DeploymentDetailResponse, DeploymentListResponse
from app.data.storage import storage
from app.models.deployment import Deployment, DeploymentCreate
from app.platform.context import get_tenant_id

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get(
    "",
    summary="List deployment events",
    description="Return deployment events with optional filters by service name "
    "and time range. Used for correlating deployments with incidents on charts.",
    response_model=DeploymentListResponse,
)
async def list_deployments(
    service: str | None = Query(None, description="Filter by service name"),
    from_ts: str | None = Query(None, alias="from", description="ISO start timestamp"),
    to_ts: str | None = Query(None, alias="to", description="ISO end timestamp"),
    limit: int = Query(50, ge=1, le=200),
) -> dict:
    deployments = await storage.list_deployments(
        service_name=service,
        from_ts=from_ts,
        to_ts=to_ts,
        limit=limit,
    )
    return {"data": deployments, "error": None}


@router.post(
    "",
    summary="Record a deployment event",
    description="Record a new deployment event for a service. Typically called by "
    "CI/CD pipelines via webhook. Used for incident correlation.",
    response_model=DeploymentDetailResponse,
)
async def create_deployment(body: DeploymentCreate) -> dict:
    deployment = Deployment(
        id=str(ULID()),
        service_name=body.service_name,
        version=body.version,
        deployed_at=datetime.now(timezone.utc).isoformat(),
        deployed_by=body.deployed_by,
        commit_sha=body.commit_sha,
        description=body.description,
        rollback_of=body.rollback_of,
        tenant_id=get_tenant_id(),
    )
    await storage.save_deployment(deployment)
    logger.info("Deployment recorded: %s %s", body.service_name, body.version)
    return {"data": deployment.model_dump(), "error": None}
