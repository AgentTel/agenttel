"""Audit log endpoints."""

from __future__ import annotations

from fastapi import APIRouter

from app.api.schemas import AuditListResponse
from app.core.audit import audit_logger
from app.models.pagination import PaginatedResponse, PaginationMeta

router = APIRouter()


@router.get(
    "",
    response_model=AuditListResponse,
    summary="List audit log entries",
    description="Return a paginated list of agent action audit entries. "
    "Optionally filter by agent ID.",
)
async def list_audit(
    agent: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict:
    entries = await audit_logger.list_entries(agent_id=agent, limit=limit, offset=offset)
    total = await audit_logger.total_count(agent_id=agent)
    return PaginatedResponse(
        data=[e.model_dump() for e in entries],
        meta=PaginationMeta(
            total=total,
            limit=limit,
            offset=offset,
            has_more=(offset + limit) < total,
        ),
    ).model_dump()
