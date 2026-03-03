"""Audit log endpoints."""

from __future__ import annotations

from fastapi import APIRouter

from app.core.audit import audit_logger

router = APIRouter()


@router.get("", response_model=dict)
async def list_audit(
    agent: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict:
    entries = await audit_logger.list_entries(agent_id=agent, limit=limit, offset=offset)
    total = await audit_logger.total_count(agent_id=agent)
    return {
        "data": [e.model_dump() for e in entries],
        "error": None,
        "meta": {"total": total},
    }
