"""What an audit entry records about who acted, where, and how it ended.

    log_action(...) ──▶ audit_facts(...) ──▶ actor_kind, actor        agent | person, and who
                                             service, operation       from the action's params
                                             outcome, outcome_detail  executed | denied | pending | failed
                                                                      | skipped (only recorded: record-only);
                                                                      a person's approval reads executed, unless
                                                                      it stands in for a run that failed
                                             approved_by              the person who approved it

Written with every entry. Rows from before these columns existed get the same
facts from the same function: once, from the storage bootstrap (only rows still
NULL), and on read until then. Their "skipped" meant a duplicate (unfilled_row_status).

Writers give ``person=`` for a person's own action, and may give service,
operation, outcome_detail and approved_by outright; anything they leave out is
derived from the entry. Rows written before ``person=`` existed are recognised
by the ``agent_id`` "user" and by the descriptions the API wrote then.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass

from agenttel_server.models.agent import RECORDED_ONLY_STATUS
from agenttel_server.models.audit import ActorKind, AuditOutcome

# The agent_id the API wrote for a person's own actions before it recorded who.
LEGACY_PERSON_AGENT_ID = "user"

# What an approved request's run records when its agent has no executor (approval.py):
# the one case where the run never writes a row of its own, even before run_logged existed.
NOT_RUNNING_SUFFIX = " isn't running, so the action wasn't carried out"

# A proposal the SLO agent waits to make is recorded as a skip with a marker in its input_data. A latency
# one waits for hours with requests (is_latency_wait, agents/slo/agent.py, _waiting_entry).
WAIT_ACTION = "skip_slo_proposal"
LATENCY_WAIT_MARKER = "hourly_readings"
# An availability proposal waiting for its sample to settle a target (is_availability_wait): a skip whose
# input_data has this marker (agents/slo/agent.py, _availability_waiting_entry).
AVAILABILITY_WAIT_MARKER = "requests_so_far"
# What ends a wait (ends_latency_wait, ends_availability_wait): a proposal whose input_data.slo_type is the
# wait's type, or a skip of it.
PROPOSAL_ACTION = "propose_slo"
LATENCY_SLO_TYPE = "latency"
AVAILABILITY_SLO_TYPE = "availability"
# A request to create an SLO through the action gate (agents/slo/tools.py): one of latency ends a wait too
# while it waits for a person (storage.proposal_wait_ends); turned down or closed, the agent goes on waiting.
CREATE_SLO_ACTION = "create_slo"

# Where an action's params name its service and operation, the first that is text and not blank.
SERVICE_KEYS = ("service", "service_name")
OPERATION_KEYS = ("operation", "operation_name")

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
    # An agent set to record-only wrote down what it would have done (RECORDED_ONLY_STATUS).
    "skipped": "skipped",
}
# Statuses that need no detail: the outcome says it all.
_PLAIN_STATUSES = frozenset({"executed", "failed", "error", "pending", "proposed", "skipped"})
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
    if reads_done(agent_id, status, output_data):
        outcome, outcome_detail = "executed", None
    elif outcome_detail is None:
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


def unfilled_row_status(status: str) -> str:
    """The status to derive an old row's facts from, for a row whose facts are still NULL.

    Every row written since these columns exist has its facts, so a row without them
    predates record-only: "skipped" on it can only be what a duplicate of an open incident
    used to say, so it reads "Duplicate", never "Would have …". The row's status stays as
    it was written.
    """
    return "duplicate" if status.strip().lower() == RECORDED_ONLY_STATUS else status


def outcome_of(status: str, output_data: Mapping[str, object]) -> AuditOutcome:
    """executed | denied | pending | failed | skipped, from the writer's status.

    An approved action counts as executed unless running it failed; "skipped" is an
    action an agent set to record-only only recorded; a status the map doesn't know
    (e.g. "duplicate", "warning") is something that was done.
    """
    key = status.strip().lower()
    if key == "approved" and output_data.get("execution_status") == "failed":
        return "failed"
    return _OUTCOMES.get(key, "executed")


def is_decision(status: str, output_data: Mapping[str, object]) -> bool:
    """A person's approve or reject decision on an approval request (approval.resolve)."""
    return status.strip().lower() in ("approved", "rejected") and bool(output_data.get("approval_id"))


def stands_in_for_run(agent_id: str, status: str, output_data: Mapping[str, object]) -> bool:
    """A decision row that is the only record of its approved action's run.

    approval.resolve records ``run_logged`` False when the run wrote no row of its own (no
    executor, an executor that raised, or one that returned without logging). Decision
    rows from before that field count only for the one case that never logged: no executor.
    """
    if not is_decision(status, output_data) or status.strip().lower() != "approved":
        return False
    logged = output_data.get("run_logged")
    if logged is not None:
        return logged is False
    return output_data.get("execution_result") == f"{agent_id}{NOT_RUNNING_SUFFIX}"


def reads_done(agent_id: str, status: str, output_data: Mapping[str, object]) -> bool:
    """A person's approval reads Done: who acted names them, and the label says they approved.
    Where the run wrote a row of its own, that row says what came of it, so Done however the run
    went; where the approval stands in for its run, Done only when the run was carried out (one
    that failed keeps the run's failure)."""
    if not is_decision(status, output_data) or status.strip().lower() != "approved":
        return False
    return not stands_in_for_run(agent_id, status, output_data) or outcome_of(status, output_data) == "executed"


def is_latency_wait(action_type: str, input_data: Mapping[str, object]) -> bool:
    """A latency proposal the SLO agent waits to make until its operation has enough hours with
    requests for a normal p99, rather than one it skipped (stopped serving, can't be met): recorded
    as a skip, with the operation's ``hourly_readings`` so far. storage.audit_activity applies the same
    rule in SQL."""
    return action_type == WAIT_ACTION and LATENCY_WAIT_MARKER in input_data


def ends_latency_wait(action_type: str, input_data: Mapping[str, object]) -> bool:
    """A latency decision on an operation that isn't a wait (is_latency_wait), after which its latency
    proposal no longer waits for hours with requests: a proposal of a latency SLO (input_data.slo_type
    "latency"; a proposal naming no type is availability's, the agent's default), or a real skip of one:
    slo_type "latency" (the cap leaves nothing, or it stopped serving with only latency missing), or none
    (it stopped serving with neither type, so the skip is of an SLO of either). A skip of availability
    alone says nothing of latency. storage.audit_activity applies the same rule in SQL."""
    slo_type = input_data.get("slo_type")
    if action_type == PROPOSAL_ACTION:
        return slo_type == LATENCY_SLO_TYPE
    if action_type != WAIT_ACTION or is_latency_wait(action_type, input_data):
        return False
    return slo_type is None or slo_type == LATENCY_SLO_TYPE


def is_availability_wait(action_type: str, input_data: Mapping[str, object]) -> bool:
    """An availability proposal the SLO agent waits to make until its sample settles a target it can keep, or
    the operation has a day of hours for a normal error rate, rather than one it skipped: recorded as a skip,
    with the operation's ``requests_so_far``. storage.audit_activity applies the same rule in SQL."""
    return action_type == WAIT_ACTION and AVAILABILITY_WAIT_MARKER in input_data


def ends_availability_wait(action_type: str, input_data: Mapping[str, object]) -> bool:
    """An availability decision on an operation that isn't a wait, after which its availability proposal no
    longer waits: a proposal of an availability SLO (input_data.slo_type "availability", or none: the agent's
    default), or a real skip of one: slo_type "availability", or none (it stopped serving with neither type).
    A wait of either type, or a skip of latency alone, says nothing of availability. storage.audit_activity
    applies the same rule in SQL."""
    slo_type = input_data.get("slo_type")
    if action_type == PROPOSAL_ACTION:
        return slo_type is None or slo_type == AVAILABILITY_SLO_TYPE
    if action_type != WAIT_ACTION or LATENCY_WAIT_MARKER in input_data or AVAILABILITY_WAIT_MARKER in input_data:
        return False
    return slo_type is None or slo_type == AVAILABILITY_SLO_TYPE


def counts_as_action(agent_id: str, status: str, output_data: Mapping[str, object]) -> bool:
    """Whether an audit row stands for an action carried out, refused or only recorded (the
    activity counts): not a request waiting for approval, and not a decision unless it
    stands in for its run. storage.audit_activity applies the same rule in SQL, and counts a
    decision that stands in for its run as the agent's, not the person's who decided."""
    if outcome_of(status, output_data) == "pending":
        return False
    return not is_decision(status, output_data) or stands_in_for_run(agent_id, status, output_data)


def _service_and_operation(
    *datas: Mapping[str, object],
) -> tuple[str | None, str | None]:
    """The first service and operation named in the action's params (or its output)."""
    service = operation = None
    for data in datas:
        service = service or _first_text(data, SERVICE_KEYS)
        operation = operation or _first_text(data, OPERATION_KEYS)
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
    return key.replace("_", " ").capitalize()  # e.g. "Duplicate", "Warning"


def _clip(text: str) -> str:
    return text if len(text) <= _DETAIL_MAX else text[: _DETAIL_MAX - 1].rstrip() + "…"
