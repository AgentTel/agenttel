"""Audit log endpoints."""

from __future__ import annotations

from fastapi import APIRouter

from agenttel_server.api.schemas import AuditListResponse
from agenttel_server.core.audit import audit_logger
from agenttel_server.models.pagination import PaginatedResponse, PaginationMeta

router = APIRouter()


@router.get(
    "",
    response_model=AuditListResponse,
    summary="List audit log entries",
    description="Return a paginated list of agent action audit entries. "
    "Optionally filter by agent ID and/or service name.",
)
async def list_audit(
    agent: str | None = None,
    service: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict:
    entries = await audit_logger.list_entries(agent_id=agent, limit=limit, offset=offset)

    # Client-side filter by service name (audit storage doesn't natively support it)
    if service:
        entries = [
            e for e in entries
            if getattr(e, "service_name", None) == service
            or (hasattr(e, "params") and isinstance(e.params, dict) and e.params.get("service") == service)
        ]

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
