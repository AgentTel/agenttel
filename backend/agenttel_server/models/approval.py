"""Approval models."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timezone
from enum import Enum

from pydantic import BaseModel, Field, computed_field


class ApprovalStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"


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


class ApprovalRequest(BaseModel):
    """A request for human approval of an agent action.

    It carries the whole action, so approving it runs that action once;
    ``execution_status`` then says whether it ran ("executed" or "failed").
    """

    id: str
    agent_id: str
    action_id: str
    action_type: str
    description: str
    reasoning: str  # why the agent wants to do this
    risk_level: str = "medium"  # "low", "medium", "high"
    params: dict[str, object] = Field(default_factory=dict)  # the action's parameters
    status: ApprovalStatus = ApprovalStatus.PENDING
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    resolved_at: datetime | None = None
    resolved_by: str | None = None
    execution_status: str | None = None  # after approval: "executed" or "failed"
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

    @computed_field  # type: ignore[prop-decorator]
    @property
    def approver_role(self) -> str:
        """The least role that can approve this. Anyone who can approve one can reject any."""
        admin_only = self.action_type in ADMIN_APPROVED_ACTIONS or self.action_type in _plugin_admin_approved
        return "admin" if admin_only else "operator"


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
