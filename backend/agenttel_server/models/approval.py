"""Approval models."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timezone
from enum import Enum

from pydantic import BaseModel, Field, computed_field, field_serializer

from agenttel_server.models.explanation import WordedBy
from agenttel_server.models.words import NoLinks

# A request's params it holds only to run with once approved (an external tool's sealed arguments,
# mcp/external_agent.py): never on an audit row (platform/audit.py), never in what the API shows of the request,
# and gone from it once it's decided or closed (storage/repositories/approvals.py).
SEALED_PARAM = "sealed_arguments"
HELD_PARAMS = frozenset({SEALED_PARAM})


def without_held(params: dict[str, object]) -> dict[str, object]:
    """``params`` with what a request holds only to run with left out."""
    return {key: value for key, value in params.items() if key not in HELD_PARAMS}


class ApprovalStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"


class ExecutionOutcome(str, Enum):
    """What came of running an approved request's action."""

    EXECUTED = "executed"
    FAILED = "failed"
    # Its run ended with no outcome saved: cancelled mid-run, or the process stopped, or the write failed, before it
    # was (platform/approval.py mark_outcomes_unknown). It may have happened or not, so nothing runs it again.
    UNKNOWN = "unknown"


# What an approved request whose outcome is unknown says it did (its execution_result), as Decisions shows it.
OUTCOME_UNKNOWN_RESULT = "Approved, but AgentTel couldn't confirm the action ran. Check before asking again."


# Approving runs the action, so it takes the role the action needs directly: an approval
# reaches no further than the person approving could go without one.
ADMIN_APPROVED_ACTIONS = frozenset({
    "add_notification_channel",
    "change_notification_channel",
    "remove_notification_channel",
    "update_agent_settings",
})

_plugin_admin_approved: set[str] = set()


def register_admin_approved_actions(action_types: Iterable[str]) -> None:
    """A plugin's own actions that only an admin may approve, from its ``register(ctx)``."""
    _plugin_admin_approved.update(action_types)


class AskedAbout(BaseModel):
    """What an agent's ask is about that its params don't name, read once as it's asked (BaseAgent.ask_slo), in one
    read, so the two can't disagree: the request keeps both (ApprovalRequest.ask_slo_id, ask_freeze_id)."""

    # The SLO it names, as an ask to lift or override a freeze names the one the freeze named.
    slo_id: str | None = None
    # The freeze it's about, for an ask to lift or override one: the one on its service as it's asked.
    freeze_id: str | None = None
    # The read failed, so neither is known (logged where it failed). A request saved on it keeps neither; the Error
    # Budget agent asks nobody to lift or override a freeze it couldn't read, and runs nothing.
    read_failed: bool = False


class ApprovalRequest(BaseModel):
    """A request for human approval of an agent action.

    It carries the whole action, so approving it runs that action once;
    ``execution_status`` then says whether it ran ("executed" or "failed"), or that it isn't known ("unknown").
    """

    id: str
    agent_id: str
    action_id: str
    action_type: str
    description: str
    # Why the agent wants to do this: the card in Decisions shows it as Markdown, and the model, a tool's caller or
    # a telemetry name a template quotes can write it, so it's saved and read with no link or image in it.
    reasoning: NoLinks
    risk_level: str = "medium"  # "low", "medium", "high"
    params: dict[str, object] = Field(default_factory=dict)  # the action's parameters (HELD_PARAMS too, until decided)
    status: ApprovalStatus = ApprovalStatus.PENDING
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    resolved_at: datetime | None = None
    resolved_by: str | None = None
    execution_status: ExecutionOutcome | None = None  # after approval: None until its run's outcome is saved
    execution_result: str | None = None
    executed_at: datetime | None = None
    # Why it closed without anyone deciding on it: status expired, "SLO removed".
    closed_reason: str | None = None
    # The SLO its ask named that its params don't, read as it was asked (BaseAgent.ask_slo): an ask to lift or
    # override a freeze names the one the freeze named. The row of each answer to it names it too, and its run's
    # and its close's (platform/approval.py), so an SLO's drill-down lists them where it lists the ask. It only
    # places those rows: an SLO's removal closes a request whose params name it (expire_for_removed_slo), not one
    # this names, and the card in Decisions lists the params. None when the ask named none, or it was saved before
    # requests kept it.
    ask_slo_id: str | None = None
    # The freeze its ask was about that its params don't name, read with ask_slo_id: a person's override, or a lift
    # a person asked for through a tool, of the freeze on its service as it was asked. Approved, it lifts that freeze
    # or nothing, never one that began since; it closes while it waits once that freeze ends (the Error Budget
    # agent). Asked with no freeze on, or with a read that failed, there's no request: it's refused before policy. So
    # None here, for such an ask, is one saved before requests kept it: it lifts whatever freeze is on when it's
    # approved, as before. The agent's own ask names its freeze in its params (freeze_id), so it keeps none here.
    ask_freeze_id: str | None = None
    # The agent cycle that asked (platform/agent_cycle.py): the cycle's rows, the decision's and the run's carry it.
    cycle_id: str | None = None
    # Who wrote what the card says: the agent's rules or the model (models/explanation.py). None: not said.
    worded_by: WordedBy | None = None

    @field_serializer("params")
    def _shown_params(self, params: dict[str, object]) -> dict[str, object]:
        """What's shown of its params, to the API and on every page: never what it holds only to run with."""
        return without_held(params)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def approver_role(self) -> str:
        """The least role that can approve this. Anyone who can approve one can reject any."""
        admin_only = self.action_type in ADMIN_APPROVED_ACTIONS or self.action_type in _plugin_admin_approved
        return "admin" if admin_only else "operator"


# Whether a channel, or the bell, has a request: {"missed_at": null}, it has, or it's on its way; {"missed_at":
# "<when>"}, it turned out not to reach it, so it's owed it again. With no record, nobody has sent it there yet.
HandoverRecord = dict[str, str | None]


class WaitingHandover(BaseModel):
    """A request waiting on a person, and who has it. Kept apart from ApprovalRequest, which the API answers with:
    neither who has it nor who asked is on that."""

    request: ApprovalRequest
    asked_by: str | None = None  # the person who made it through a tool; None: nobody did, and its message names the agent
    handed: dict[str, HandoverRecord]  # by a channel's id, or the bell


class ApprovalDecision(BaseModel):
    """Human decision on an approval request."""

    approved: bool
    comment: str = ""
    decided_by: str = "user"


class ApprovalCount(BaseModel):
    """How many approval requests an agent created for one action type that have a status now."""

    agent_id: str
    action_type: str
    status: ApprovalStatus
    count: int
