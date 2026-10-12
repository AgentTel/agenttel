"""Deployment event endpoints for CI/CD correlation.

GET  /api/deployments — list deployments with service/time filters
POST /api/deployments — record a deployment event (from CI/CD webhook)

NOTE: Storage layer not yet implemented — returns empty stubs.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Query

from agenttel_server.api.response_models import DeploymentDetailResponse, DeploymentListResponse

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
    # Storage layer not yet implemented
    return {"data": [], "error": None}


@router.post(
    "",
    summary="Record a deployment event",
    description="Record a new deployment event for a service. Typically called by "
    "CI/CD pipelines via webhook. Used for incident correlation.",
    response_model=DeploymentDetailResponse,
)
async def create_deployment(body: dict) -> dict:
    # Storage layer not yet implemented
    return {"data": body, "error": None}
