"""What an audit entry records about who acted, where, and how it ended.

    log_action(...) ──▶ audit_facts(...) ──▶ actor_kind, actor        agent | person, and who
                                             service, operation       from the action's params
                                             outcome, outcome_detail  executed | denied | pending | failed
                                             approved_by              the person who approved it

Written with every entry. Rows from before these columns existed get the same
facts from the same function: once, from the storage bootstrap (only rows still
NULL), and on read until then.

Writers give ``person=`` for a person's own action, and may give service,
operation, outcome_detail and approved_by outright; anything they leave out is
derived from the entry. Rows written before ``person=`` existed are recognised
by the ``agent_id`` "user" and by the descriptions the API wrote then.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass

from agenttel_server.models.audit import ActorKind, AuditOutcome

# The agent_id the API wrote for a person's own actions before it recorded who.
LEGACY_PERSON_AGENT_ID = "user"

_SERVICE_KEYS = ("service", "service_name")
_OPERATION_KEYS = ("operation", "operation_name")

_OUTCOMES: dict[str, AuditOutcome] = {
    "executed": "executed",
    "approved": "executed",
    "pending": "pending",
    "pending_approval": "pending",
    "proposed": "pending",
    "denied": "denied",
    "rejected": "denied",
    "failed": "failed",
    "error": "failed",
}
# Statuses that need no detail: the outcome says it all.
_PLAIN_STATUSES = frozenset({"executed", "failed", "error", "pending", "proposed"})
_DETAIL_MAX = 200

# What the API wrote before it recorded the person (kept for those rows).
_LEGACY_MANUAL_FREEZE = re.compile(r"^Manual (?:un)?freeze: (?P<service>\S+) by (?P<person>.+)$")
_LEGACY_SETTINGS_CHANGE = re.compile(r" by (?P<person>[^\s:]+)$")
_LEGACY_DECISION = re.compile(r"^(?P<verb>Approved|Rejected) by (?P<person>[^:]+): ")


@dataclass(frozen=True)
class AuditFacts:
    actor_kind: ActorKind
    actor: str
    service: str | None
    operation: str | None
    outcome: AuditOutcome
    outcome_detail: str | None
    approved_by: str | None

    def as_dict(self) -> dict[str, str | None]:
        return asdict(self)


def audit_facts(
    *,
    agent_id: str,
    action_type: str,
    description: str,
    input_data: Mapping[str, object],
    output_data: Mapping[str, object],
    status: str,
    person: str | None = None,
    service: str | None = None,
    operation: str | None = None,
    outcome_detail: str | None = None,
    approved_by: str | None = None,
) -> AuditFacts:
    """The facts for one entry: what the writer gave, the rest derived from the entry."""
    legacy_freeze = _LEGACY_MANUAL_FREEZE.match(description)
    decision = _LEGACY_DECISION.match(description) if status in ("approved", "rejected") else None

    if person is None:
        if agent_id == LEGACY_PERSON_AGENT_ID:
            person = LEGACY_PERSON_AGENT_ID
        elif legacy_freeze:
            person = legacy_freeze["person"]
        elif action_type == "update_agent_settings":
            match = _LEGACY_SETTINGS_CHANGE.search(description)
            person = match["person"] if match else LEGACY_PERSON_AGENT_ID

    found_service, found_operation = _service_and_operation(input_data, output_data)
    service = service or found_service or (legacy_freeze["service"] if legacy_freeze else None)
    operation = operation or found_operation

    if approved_by is None and decision and decision["verb"] == "Approved":
        approved_by = decision["person"].strip()

    outcome = outcome_of(status, output_data)
    if outcome_detail is None:
        outcome_detail = _detail(status, outcome, output_data, approved_by, decision)

    return AuditFacts(
        actor_kind="person" if person else "agent",
        actor=person or agent_id,
        service=service,
        operation=operation,
        outcome=outcome,
        outcome_detail=outcome_detail,
        approved_by=approved_by,
    )


def outcome_of(status: str, output_data: Mapping[str, object]) -> AuditOutcome:
    """executed | denied | pending | failed, from the writer's status.

    An approved action counts as executed unless running it failed; a status the
    map doesn't know (e.g. "skipped", "warning") is something that was done.
    """
    key = status.strip().lower()
    if key == "approved" and output_data.get("execution_status") == "failed":
        return "failed"
    return _OUTCOMES.get(key, "executed")


def _service_and_operation(
    *datas: Mapping[str, object],
) -> tuple[str | None, str | None]:
    """The first service and operation named in the action's params (or its output)."""
    service = operation = None
    for data in datas:
        service = service or _first_text(data, _SERVICE_KEYS)
        operation = operation or _first_text(data, _OPERATION_KEYS)
    return service, operation


def _first_text(data: Mapping[str, object], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _detail(
    status: str,
    outcome: AuditOutcome,
    output_data: Mapping[str, object],
    approved_by: str | None,
    decision: re.Match[str] | None,
) -> str | None:
    key = status.strip().lower()
    if key == "pending_approval":
        return "Waiting for approval"
    if key == "denied":
        return "Denied by policy"
    if key == "rejected":
        return f"Rejected by {decision['person'].strip()}" if decision else "Rejected"
    if outcome == "failed":
        for field in ("execution_result", "result", "message", "error"):
            value = output_data.get(field)
            if isinstance(value, str) and value.strip():
                return _clip(value.strip())
        return None
    if key == "approved":
        return f"Approved by {approved_by}" if approved_by else "Approved"
    if key in _PLAIN_STATUSES or not key:
        return None
    return key.replace("_", " ").capitalize()  # e.g. "Skipped", "Warning"


def _clip(text: str) -> str:
    return text if len(text) <= _DETAIL_MAX else text[: _DETAIL_MAX - 1].rstrip() + "…"
