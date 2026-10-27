"""Audit log endpoints: what the agents and people did, newest first.

    GET /api/audit?agent=&action=&outcome=&service=&actor=&include_routine=&from=&to=&limit=&cursor=

    filters ─▶ AuditQuery ─▶ storage (tenant-scoped, keyset by (timestamp, id))
    entries ─▶ audit_view: labels from platform/audit_labels.py, names from the agents' metadata
"""

from __future__ import annotations

import base64
import binascii
import json
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Query

from agenttel_server.agents.registry import agent_registry
from agenttel_server.api.schemas import AuditListResponse
from agenttel_server.core.audit import audit_logger
from agenttel_server.models.audit import ActorKind, AuditOutcome, AuditQuery
from agenttel_server.platform.audit_labels import audit_view, routine_action_types
from agenttel_server.platform.time_range import CLOCK_SKEW, MAX_RANGE, TimeRangeError, parse_time

router = APIRouter()

_BAD_CURSOR = "cursor is not one this endpoint returned"


@router.get(
    "",
    response_model=AuditListResponse,
    summary="List audit log entries",
    description="What the agents and people did, newest first, with each action as a plain verb. "
    "Filter by agent, action type, outcome, service, actor kind and time range (from/to: ISO 8601 "
    "or now, now-15m, now-1h, now-7d; at most 90 days). Routine entries (periodic reports, "
    "proposal re-checks) are left out unless include_routine=true, or the action filter names "
    "one. Page with the cursor in "
    "meta.next_cursor, which is null on the last page.",
)
async def list_audit(
    agent: str | None = Query(None, description="Agent id, e.g. slo-agent"),
    action: str | None = Query(None, description="Action type, e.g. burn_rate_alert"),
    outcome: AuditOutcome | None = Query(None, description="executed, denied, pending or failed"),
    service: str | None = Query(None, description="Only entries about this service"),
    actor: ActorKind | None = Query(None, description="agent or person"),
    include_routine: bool = Query(False, description="Include periodic reports and other bookkeeping"),
    from_: str | None = Query(None, alias="from", description="Start: ISO 8601, or now-<n><m|h|d>"),
    to: str | None = Query(None, description="End (exclusive): ISO 8601, now or now-<n><m|h|d>"),
    limit: int = Query(50, ge=1, le=200, description="Entries per page"),
    cursor: str | None = Query(None, description="meta.next_cursor from the previous page"),
    offset: int = Query(0, ge=0, description="Entries to skip; older callers only, use cursor"),
) -> dict:
    if cursor is not None and offset:
        raise HTTPException(status_code=422, detail="give either cursor or offset, not both")
    after = _decode_cursor(cursor) if cursor is not None else None
    start, end = _bounds(from_, to)

    query = AuditQuery(
        agent_id=agent or None,
        action_type=action or None,
        outcome=outcome,
        service=service or None,
        actor_kind=actor,
        # An action asked for by name is shown even when it's routine.
        exclude_action_types=() if include_routine else tuple(sorted(routine_action_types() - {action})),
        start=start,
        end=end,
    )
    page = await audit_logger.page(query, limit=limit, offset=offset, after=after)
    total = await audit_logger.count(query)
    agent_names = {
        agent_id: registered.name
        for agent_id in {e.actor or e.agent_id for e in page.entries}
        if (registered := agent_registry.get(agent_id)) is not None
    }
    next_cursor = _encode_cursor(page.next_key) if page.next_key else None
    return {
        "data": [audit_view(e, agent_names) for e in page.entries],
        "meta": {
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": next_cursor is not None,
            "next_cursor": next_cursor,
        },
        "error": None,
    }


def _bounds(from_: str | None, to: str | None) -> tuple[datetime | None, datetime | None]:
    """[start, end) from the from/to parameters; either may be left open.

    Same grammar as every time range (platform/time_range.py). A range with a
    start covers at most 90 days, and to can't be in the future.
    """
    if from_ is None and to is None:
        return None, None
    now = datetime.now(timezone.utc)
    try:
        end = parse_time(to, now) if to is not None else None
        start = parse_time(from_, now) if from_ is not None else None
    except TimeRangeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    if end is not None and end > now + CLOCK_SKEW:
        raise HTTPException(status_code=422, detail="to is in the future")
    if start is not None:
        upper = min(end, now) if end is not None else now
        if start >= upper:
            raise HTTPException(status_code=422, detail="from must be before to")
        if upper - start > MAX_RANGE:
            raise HTTPException(status_code=422, detail="a range covers at most 90 days")
    return start, end


def _encode_cursor(key: tuple[str, str]) -> str:
    raw = json.dumps(list(key), separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[str, str]:
    try:
        raw = base64.urlsafe_b64decode((cursor + "=" * (-len(cursor) % 4)).encode())
        timestamp, entry_id = json.loads(raw)
        if not isinstance(timestamp, str) or not isinstance(entry_id, str):
            raise ValueError(_BAD_CURSOR)
        datetime.fromisoformat(timestamp)
    except (binascii.Error, UnicodeDecodeError, TypeError, ValueError):
        raise HTTPException(status_code=422, detail=_BAD_CURSOR) from None
    return timestamp, entry_id
