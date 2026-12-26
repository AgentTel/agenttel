"""Audit log endpoints: what the agents and people did, newest or oldest first, and counted.

    GET /api/audit?agent=&action=&outcome=&service=&slo=&operation_alerts=&actor=&include_routine=&from=&to=&order=&limit=&cursor=

    filters ─▶ AuditQuery ─▶ storage (tenant-scoped, keyset by (timestamp, id) either way)
    slo ─────▶ the entries whose input names that SLO (slo_id, or an slo_id in slos), or names none, and
               for a service-wide SLO its operations' burn-rate alerts (unless operation_alerts=false):
               what an SLO chart's drill-down lists, so it reads no row it would leave out
    entries ─▶ audit_view: labels from platform/audit_labels.py, names from the agents' metadata
    an answer a run kept for whoever asked (output_data.details.answer: an approved external tool call's)
             ─▶ shown to the person who asked (input_data.asked_by) and to operators and admins; a viewer
               else gets the row without it

    A cursor names the order it was made in ([order, timestamp, id]) and works only in that one.

    GET /api/audit/summary?from&to&include_routine= ─▶ counts by actor and action label
        (platform/audit_summary.py): two storage reads and the agent registry
"""

from __future__ import annotations

import base64
import binascii
import json
from datetime import datetime, timezone
from typing import get_args

from fastapi import APIRouter, Depends, HTTPException, Query

from agenttel_server.agents.registry import agent_registry
from agenttel_server.api.schemas import AuditListResponse, AuditSummaryResponse
from agenttel_server.api.time_range import requested_range_7d
from agenttel_server.auth.dependencies import get_current_user
from agenttel_server.auth.models import ROLE_RANK, Role, UserResponse
from agenttel_server.core.audit import audit_logger
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentStatus
from agenttel_server.models.audit import (
    ActivityAgent,
    ActorKind,
    AuditOrder,
    AuditOutcome,
    AuditQuery,
    AuditSummaryMeta,
)
from agenttel_server.models.pagination import MAX_OFFSET
from agenttel_server.platform.audit_labels import (
    agent_display_name,
    audit_view,
    routine_action_types,
)
from agenttel_server.platform.audit_summary import summarize_activity
from agenttel_server.platform.time_range import (
    CLOCK_SKEW,
    MAX_RANGE,
    TimeRange,
    TimeRangeError,
    parse_time,
)

router = APIRouter()

_BAD_CURSOR = "cursor is not one this endpoint returned"


@router.get(
    "",
    response_model=AuditListResponse,
    summary="List audit log entries",
    description="What the agents and people did, newest first, with each action as a plain verb; "
    "order=oldest lists them oldest first, so a range reads from its start (the first entries "
    "from `from` on). Entries with the same time come by id in the same direction: the highest "
    "id first when newest first, the lowest when oldest first. "
    "An action an agent set to record-only only recorded has outcome `skipped` and reads "
    "\"Would have …\", except a wait: a latency wait (skip_slo_proposal with input_data.hourly_readings) "
    "reads \"Waiting to propose a latency SLO\" and an availability wait (input_data.requests_so_far) "
    "\"Waiting to propose an availability SLO\", as one done does: a wait isn't gated by policy. "
    "Filter by agent, action type, outcome, service, SLO, actor kind and time range (from/to: ISO 8601 "
    "or now, now-15m, now-1h, now-7d; at most 90 days). slo keeps the entries whose input names "
    "that SLO (input_data.slo_id, or an slo_id in input_data.slos) and those that name no SLO, "
    "as an SLO's chart lists them; for a service-wide SLO, also the burn-rate alerts whose input "
    "names an SLO on one of its service's operations (a removed one too), not a person's approval "
    "or rejection of one; operation_alerts=false leaves those alerts out. Routine entries "
    "(periodic reports, proposal re-checks) are left out unless include_routine=true, or the "
    "action filter names one. Page with the cursor in "
    "meta.next_cursor, which is null on the last page. A cursor works only with the order it "
    "came from: in the other it's a 422.",
)
async def list_audit(
    agent: str | None = Query(None, description="Agent id, e.g. slo-agent"),
    action: str | None = Query(None, description="Action type, e.g. burn_rate_alert"),
    outcome: AuditOutcome | None = Query(
        None, description="executed, denied, pending, failed or skipped (only recorded: record-only)",
    ),
    service: str | None = Query(None, description="Only entries about this service"),
    slo: str | None = Query(
        None, description="SLO id: only entries that name this SLO, or name none (and, for a service-wide SLO, "
        "its operations' burn-rate alerts)",
    ),
    operation_alerts: bool = Query(
        True, description="With slo a service-wide SLO: false leaves out its operations' burn-rate alerts",
    ),
    actor: ActorKind | None = Query(None, description="agent or person"),
    include_routine: bool = Query(False, description="Include periodic reports and other bookkeeping"),
    from_: str | None = Query(None, alias="from", description="Start: ISO 8601, or now-<n><m|h|d>"),
    to: str | None = Query(None, description="End (exclusive): ISO 8601, now or now-<n><m|h|d>"),
    order: AuditOrder = Query(
        "newest", description="newest (the default) or oldest: oldest first reads a range from its start",
    ),
    limit: int = Query(50, ge=1, le=200, description="Entries per page"),
    cursor: str | None = Query(
        None, description="meta.next_cursor from the previous page, asked for in the same order",
    ),
    offset: int = Query(0, ge=0, le=MAX_OFFSET, description="Entries to skip; older callers only, use cursor"),
    user: UserResponse = Depends(get_current_user),
) -> dict:
    if cursor is not None and offset:
        raise HTTPException(status_code=422, detail="give either cursor or offset, not both")
    after = _decode_cursor(cursor, order) if cursor is not None else None
    start, end = _bounds(from_, to)

    query = AuditQuery(
        agent_id=agent or None,
        action_type=action or None,
        outcome=outcome,
        service=service or None,
        slo_id=slo or None,
        operation_alerts=operation_alerts,
        actor_kind=actor,
        # An action asked for by name is shown even when it's routine.
        exclude_action_types=() if include_routine else tuple(sorted(routine_action_types() - {action})),
        start=start,
        end=end,
        order=order,
    )
    page = await audit_logger.page(query, limit=limit, offset=offset, after=after)
    total = await audit_logger.count(query)
    agent_names = {
        agent_id: registered.name
        for agent_id in {e.actor or e.agent_id for e in page.entries}
        if (registered := agent_registry.get(agent_id)) is not None
    }
    next_cursor = _encode_cursor(order, page.next_key) if page.next_key else None
    return {
        "data": [_shown_to(audit_view(e, agent_names), user) for e in page.entries],
        "meta": {
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": next_cursor is not None,
            "next_cursor": next_cursor,
        },
        "error": None,
    }


@router.get(
    "/summary",
    response_model=AuditSummaryResponse,
    summary="Count what the agents and people did",
    description="What each agent and person did in the range (from/to or window; the last 7 days "
    "by default, as GET /api/report), one group per actor and action label: synonym action types "
    "merge, and `action_types` lists them. `count` is the actions carried out or refused in the "
    "range (`outcomes`: executed, failed, denied); `outcomes.skipped` counts the ones an agent set "
    "to record-only only recorded, which aren't in `count` and group apart under a \"Would have …\" "
    "label. The SLO agent's latency proposals waiting for hours with requests, recorded as "
    "skip_slo_proposal with input_data.hourly_readings, group apart from its other skips under "
    "\"Waiting to propose a latency SLO\", with `latency_wait` true; a wait isn't gated by policy, so "
    "one only recorded under record-only is in that group too (`outcomes.skipped`), never under "
    "\"Would have …\". That group counts only the operations still waiting at the end of the range: "
    "those with no latency SLO at its end whose last latency event in it is a wait, not a latency "
    "proposal (propose_slo with input_data.slo_type latency, however it ended, only recorded too), a "
    "skip of a latency SLO that isn't a wait (input_data.slo_type latency, or null for an SLO of either "
    "type), a request to propose a latency SLO (an approval request for propose_slo with "
    "params.slo_type latency, whatever its status), a request to create one still waiting for a person "
    "at the range's end (create_slo with params.slo_type latency, pending then), or a latency SLO made "
    "on the operation (removed since or not). "
    "Availability waits (skip_slo_proposal with input_data.requests_so_far: no target yet, as the requests "
    "so far can't settle one it would keep) group the same way under \"Waiting to propose an availability "
    "SLO\", with `availability_wait` true, ended by the same events of availability (a proposal, request "
    "or SLO naming no type is availability's). "
    "A group is returned when its count, approvals.asked or outcomes.skipped is above 0. "
    "`approvals` counts the requests created in the "
    "range by their status now (asked = approved + rejected + waiting_now + closed, closed being those that closed with nobody deciding). Rows waiting for "
    "approval and approval decisions aren't counted, except a decision whose action's run wrote "
    "no row of its own. `subjects` is up to 5 services and operations, most frequent first. "
    "Routine entries are left out and counted in meta.routine_left_out unless "
    "include_routine=true. Order: agents in meta.agents order, then other agents and AgentTel, "
    "then people; within an actor by count, then label. meta.agents lists every registered agent.",
)
async def audit_summary(
    time_range: TimeRange = Depends(requested_range_7d),
    include_routine: bool = Query(False, description="Return the routine entries as groups too"),
) -> dict:
    activity = await storage.audit_activity(time_range.start, time_range.end)
    approvals = await storage.count_approvals_by_action(time_range.start, time_range.end)
    wait_ends = await storage.proposal_wait_ends(time_range.start, time_range.end)
    registered = agent_registry.list_all()
    agents = [
        ActivityAgent(actor=a.id, actor_label=agent_display_name(a.name), running=a.status == AgentStatus.RUNNING)
        for a in registered
    ]
    groups, routine_left_out = summarize_activity(
        activity, approvals, agents, {a.id: a.name for a in registered},
        include_routine=include_routine, wait_ends=wait_ends,
    )
    meta = AuditSummaryMeta(from_=time_range.start, to=time_range.end, routine_left_out=routine_left_out, agents=agents)
    return {
        "data": [g.model_dump() for g in groups],
        "meta": meta.model_dump(by_alias=True),
        "error": None,
    }


def _shown_to(view: dict[str, object], user: UserResponse) -> dict[str, object]:
    """A row as ``user`` reads it: an answer kept for whoever asked (output_data.details.answer) only for the person
    who asked, an operator or an admin."""
    output, asked = view.get("output_data"), view.get("input_data")
    details = output.get("details") if isinstance(output, dict) else None
    if not isinstance(details, dict) or "answer" not in details:
        return view
    asked_by = asked.get("asked_by") if isinstance(asked, dict) else None
    if ROLE_RANK[user.role] >= ROLE_RANK[Role.OPERATOR] or (asked_by and asked_by == user.username):
        return view
    shown_details = {key: value for key, value in details.items() if key != "answer"}
    return {**view, "output_data": {**output, "details": shown_details}}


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


def _encode_cursor(order: AuditOrder, key: tuple[str, str]) -> str:
    raw = json.dumps([order, *key], separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_cursor(cursor: str, order: AuditOrder) -> tuple[str, str]:
    """The (timestamp, id) a page continues after, from a cursor made in ``order``.

    A cursor made before cursors named their order ([timestamp, id]) is newest first's.
    """
    try:
        raw = base64.urlsafe_b64decode((cursor + "=" * (-len(cursor) % 4)).encode())
        decoded = json.loads(raw)
        if not isinstance(decoded, list):
            raise ValueError(_BAD_CURSOR)
        made_in, timestamp, entry_id = ["newest", *decoded] if len(decoded) == 2 else decoded
        if made_in not in get_args(AuditOrder) or not isinstance(timestamp, str) or not isinstance(entry_id, str):
            raise ValueError(_BAD_CURSOR)
        datetime.fromisoformat(timestamp)
    except (binascii.Error, UnicodeDecodeError, TypeError, ValueError, RecursionError):  # nested past json's depth
        raise HTTPException(status_code=422, detail=_BAD_CURSOR) from None
    if made_in != order:
        raise HTTPException(status_code=422, detail=f"{_BAD_CURSOR} for order={order}")
    return timestamp, entry_id
