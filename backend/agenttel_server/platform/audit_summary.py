"""What the agents and people did in a range, counted (GET /api/audit/summary).

    storage.audit_activity(from, to) ──────▶ actions carried out, refused or only recorded: by
                                              actor, type, outcome and subject (pending rows and
                                              approval decisions left out, unless a decision is the
                                              only record of its run: audit_facts.counts_as_action;
                                              then it counts as the run, the agent's, not the person's)
    count_requests_by_action(...) ─▶ requests created in the range, by status now (platform/approval.py)
    storage.proposal_wait_ends(from, to) ───▶ what else ends a wait, by operation and type (below)
            │
            ▼
    one group per actor and action label (synonym types merge: "Recorded a freeze"; rows only
    recorded under record-only read "Would have …", so they group apart from actions taken; latency
    waits read "Waiting to propose a latency SLO", and availability waits "Waiting to propose an
    availability SLO", apart from the skips of their type, done or only recorded: a wait isn't gated by
    policy, so one only recorded is in that group, in outcomes.skipped)
        count = executed + failed + denied; outcomes.skipped counts the rows only recorded
        approvals.asked = approved + rejected + waiting_now + closed
        routine types left out and counted (by count), unless asked for

Asking is counted only from the approvals table, so the agent loop (which writes a pending
row) and the action gate (which doesn't) count the same way.

Each wait group holds only the operations still waiting at the end of the range, as the Report
says them ("until each has 5 hours with requests"). Anything that means an operation no longer waits
ends its wait. For latency (availability reads the same with its own type, a proposal or request naming
no type being availability's: audit_facts.ends_availability_wait):

    an operation's latency events in the range, whoever made them:
        a wait (audit_facts.is_latency_wait), done or only recorded under record-only
        a latency proposal, or a real skip of a latency SLO, however it ended, only recorded too
          (audit_facts.ends_latency_wait): one the agent would have made ends a wait as one it made does
        a request to propose a latency SLO, whatever came of it, or a latency SLO made
        a request to create a latency SLO still waiting for a person at the range's end (these last two
          lines: storage.proposal_wait_ends; one turned down or closed leaves the agent waiting)
    it has a latency SLO at the range's end ──▶ its waits are left out, whenever the SLO was made
    otherwise, the last is a wait ───────────▶ its waits count (the agent says a wait again a week on:
                                               one subject)
    otherwise ───────────────────────────────▶ its waits are left out (a proposal or skip that ended
                                               them counts in its own group)
    a wait and an end at the same instant: the end is taken as last
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime

from agenttel_server.models.approval import ApprovalCount, ApprovalStatus
from agenttel_server.models.audit import (
    ActivityAgent,
    ActivityApprovals,
    ActivityGroup,
    ActivityOutcomes,
    ActivitySubject,
    AuditActivityCount,
    ProposalWaitEnd,
)
from agenttel_server.platform.audit_facts import (
    AVAILABILITY_SLO_TYPE,
    LATENCY_SLO_TYPE,
    LEGACY_PERSON_AGENT_ID,
)
from agenttel_server.platform.audit_labels import (
    AVAILABILITY_WAIT_LABEL,
    LATENCY_WAIT_LABEL,
    SYSTEM_ACTOR_LABELS,
    action_label_for,
    is_routine,
    label_for_actor,
)

MAX_SUBJECTS = 5

_APPROVAL_FIELDS = {
    ApprovalStatus.APPROVED: "approved",
    ApprovalStatus.REJECTED: "rejected",
    ApprovalStatus.PENDING: "waiting_now",
    ApprovalStatus.EXPIRED: "closed",  # a recovery, an edit or a removal closed it: it was still asked
}


@dataclass
class _Group:
    actor_kind: str
    actor: str
    label: str
    types: set[str] = field(default_factory=set)
    outcomes: ActivityOutcomes = field(default_factory=ActivityOutcomes)
    approvals: ActivityApprovals = field(default_factory=ActivityApprovals)
    subjects: Counter[tuple[str, str | None]] = field(default_factory=Counter)

    @property
    def count(self) -> int:
        return self.outcomes.executed + self.outcomes.failed + self.outcomes.denied


def summarize_activity(
    activity: Sequence[AuditActivityCount],
    approvals: Sequence[ApprovalCount],
    agents: Sequence[ActivityAgent],
    agent_names: Mapping[str, str],
    *,
    include_routine: bool = False,
    wait_ends: Sequence[ProposalWaitEnd] = (),
) -> tuple[list[ActivityGroup], int]:
    """The groups in the order the page shows them, and how many routine actions were
    left out (0 with ``include_routine``).

    ``agents``: every registered agent in display order; ``agent_names`` their names by id.
    ``wait_ends``: what ends a wait beyond the audit rows (storage.proposal_wait_ends).
    A group is kept when it counts an action, an approval request or an action only recorded.
    """
    groups: dict[tuple[str, str, str], _Group] = {}

    def group(actor_kind: str, actor: str, action_type: str, label: str) -> _Group:
        found = groups.setdefault((actor_kind, actor, label), _Group(actor_kind, actor, label))
        found.types.add(action_type)
        return found

    waiting = {
        LATENCY_WAIT_LABEL: _still_waiting(activity, wait_ends, LATENCY_SLO_TYPE),
        AVAILABILITY_WAIT_LABEL: _still_waiting(activity, wait_ends, AVAILABILITY_SLO_TYPE),
    }
    for row in activity:
        label = action_label_for(
            row.action_type, row.outcome, latency_wait=row.latency_wait, availability_wait=row.availability_wait,
        )
        if label in waiting and (row.service, row.operation) not in waiting[label]:
            continue
        found = group(row.actor_kind, row.actor, row.action_type, label)
        setattr(found.outcomes, row.outcome, getattr(found.outcomes, row.outcome) + row.count)
        if row.service:
            found.subjects[(row.service, row.operation)] += row.count

    for row in approvals:
        name = _APPROVAL_FIELDS.get(row.status)
        if name is None:  # a status this doesn't know
            continue
        found = group("agent", row.agent_id, row.action_type, action_label_for(row.action_type, None))
        setattr(found.approvals, name, getattr(found.approvals, name) + row.count)
        found.approvals.asked += row.count

    order = {agent.actor: i for i, agent in enumerate(agents)}
    result: list[tuple[tuple, ActivityGroup]] = []
    routine_left_out = 0
    for found in groups.values():
        routine = all(is_routine(t) for t in found.types)
        if routine and not include_routine:
            routine_left_out += found.count
            continue
        if found.count <= 0 and found.approvals.asked <= 0 and found.outcomes.skipped <= 0:
            continue
        actor_label = label_for_actor(found.actor_kind, found.actor, agent_names)
        top = sorted(found.subjects.items(), key=lambda item: (-item[1], item[0][0], item[0][1] or ""))
        view = ActivityGroup(
            actor_kind=found.actor_kind,
            actor=found.actor,
            actor_label=actor_label,
            action_label=found.label,
            action_types=sorted(found.types),
            latency_wait=found.label == LATENCY_WAIT_LABEL,
            availability_wait=found.label == AVAILABILITY_WAIT_LABEL,
            routine=routine,
            count=found.count,
            outcomes=found.outcomes,
            approvals=found.approvals,
            subjects=[ActivitySubject(service=s, operation=o) for (s, o), _ in top[:MAX_SUBJECTS]],
            subjects_total=len(found.subjects),
        )
        result.append(((*_actor_rank(found, actor_label, order), found.actor, -found.count, found.label), view))
    result.sort(key=lambda item: item[0])
    return [view for _, view in result], routine_left_out


def _still_waiting(
    activity: Sequence[AuditActivityCount], wait_ends: Sequence[ProposalWaitEnd], slo_type: str,
) -> set[tuple[str | None, str | None]]:
    """The (service, operation) with no SLO of ``slo_type`` at the range's end whose last event of the type in
    the range is a wait: one later than its last proposal, real skip, request or SLO made of the type, if any."""
    latency = slo_type == LATENCY_SLO_TYPE
    last_wait: dict[tuple[str | None, str | None], datetime] = {}
    last_end: dict[tuple[str | None, str | None], datetime] = {}

    def ended(subject: tuple[str | None, str | None], at: datetime) -> None:
        last_end[subject] = max(at, last_end.get(subject, at))

    for row in activity:
        if row.latency_wait if latency else row.availability_wait:
            subject = (row.service, row.operation)
            last_wait[subject] = max(row.last_at, last_wait.get(subject, row.last_at))
        elif row.ends_latency_wait if latency else row.ends_availability_wait:
            ended((row.service, row.operation), row.last_at)
    has_slo: set[tuple[str | None, str | None]] = set()
    for end in wait_ends:
        if end.slo_type != slo_type:
            continue
        subject = (end.service, end.operation)
        if end.has_slo:
            has_slo.add(subject)
        if end.last_at is not None:
            ended(subject, end.last_at)
    return {
        subject for subject, at in last_wait.items()
        if subject not in has_slo and (subject not in last_end or at > last_end[subject])
    }


def _actor_rank(found: _Group, actor_label: str, order: Mapping[str, int]) -> tuple:
    """Registered agents in display order, then other agents, then AgentTel, then people
    (the unnamed "Someone" last)."""
    if found.actor_kind == "person":
        return (3, found.actor == LEGACY_PERSON_AGENT_ID, actor_label.lower())
    if found.actor in order:
        return (0, order[found.actor], "")
    if found.actor in SYSTEM_ACTOR_LABELS:
        return (2, False, actor_label.lower())
    return (1, False, actor_label.lower())
