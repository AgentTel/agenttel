"""Agent-related models."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum

from pydantic import BaseModel, Field, PrivateAttr, field_validator

from agenttel_server.models.explanation import WordedBy


class AgentStatus(str, Enum):
    IDLE = "idle"
    RUNNING = "running"
    STOPPED = "stopped"
    ERROR = "error"


class AgentPolicy(str, Enum):
    """How an agent's actions are handled: ``AgentConfig.policy``."""

    REQUIRE_APPROVAL = "require-approval"  # ask a person first (the default)
    AUTO_APPROVE = "auto-approve"  # act on its own
    RECORD_ONLY = "record-only"  # keep running, but only record what it would do
    DISABLED = "disabled"  # the agent's loop doesn't run


AGENT_POLICIES: frozenset[str] = frozenset(policy.value for policy in AgentPolicy)
# The 422 a setting with any other policy gets.
UNKNOWN_POLICY_MESSAGE = "Policy must be one of auto-approve, require-approval, record-only or disabled"

# The status an action gets, and its audit row, when the agent only recorded it
# (record-only): nothing ran and nobody was asked.
RECORDED_ONLY_STATUS = "skipped"


class CycleOutcome(str, Enum):
    """How one agent cycle ended, for a tenant (platform/agent_cycle.py). One per cycle: the first that applies, in
    this order. A cycle the breaker skips isn't one."""

    ERROR = "error"  # it raised: nothing after the failure ran
    REFUSED = "refused"  # the action gate refused an action it decided: denied by policy or over a cap
    BUDGET_EXHAUSTED = "budget_exhausted"  # it wanted the LLM and its token budget was spent: its rules answered
    LLM_FALLBACK = "llm_fallback"  # an LLM call failed or its reply didn't fit the schema: its rules answered
    OK = "ok"  # it ran to the end; with no key, the rules answering is ok


class AgentConfig(BaseModel):
    """Per-agent configuration."""

    loop_interval_seconds: int = 30
    policy: str = AgentPolicy.REQUIRE_APPROVAL.value  # an AgentPolicy value
    enabled: bool = True
    params: dict[str, str | int | float | bool] = Field(default_factory=dict)


class AgentConfigUpdate(BaseModel):
    """A partial agent configuration: only the fields sent change, and
    ``params`` merges key by key into the existing ones."""

    loop_interval_seconds: int | None = None
    policy: str | None = None
    enabled: bool | None = None
    params: dict[str, str | int | float | bool] | None = None

    @field_validator("params")
    @classmethod
    def _names_no_tenant(cls, params: dict[str, str | int | float | bool] | None) -> dict[str, str | int | float | bool] | None:
        """An agent works for the tenant in context. A setting can't point it at another."""
        if params and "tenant_id" in params:
            raise ValueError("params can't hold tenant_id")
        return params


class AgentAction(BaseModel):
    """A single action taken (or proposed) by an agent."""

    id: str
    agent_id: str
    action_type: str  # e.g. "propose_slo", "budget_warning"
    description: str
    params: dict[str, object] = Field(default_factory=dict)
    status: str = "pending"  # "pending", "approved", "rejected", "executed", "failed"
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    executed_at: datetime | None = None
    result: str | None = None
    # Whoever builds an action says whose it is: models read no request context.
    tenant_id: str
    # The person who approved it, for an action run on approval (ApprovalWorkflow._run); None otherwise.
    approved_by: str | None = None
    # The cycle that decided it (platform/agent_cycle.py), which its audit row, its request and the cycle's LLM calls
    # carry too. None for one no cycle decided, such as a person's request.
    cycle_id: str | None = None
    # Who wrote its description: its agent's rules or the model (models/explanation.py). None: not said.
    worded_by: WordedBy | None = None
    # The freeze the request it runs for was asked about and kept beside its params (ApprovalRequest.ask_freeze_id),
    # for an action run on approval (ApprovalWorkflow._run): it lifts that freeze or nothing. None otherwise, and for
    # a request that kept none.
    ask_freeze_id: str | None = None
    # The cadence stamps its decision wrote (BaseAgent.stamp_decided): not part of its record.
    _stamps: list[str] = PrivateAttr(default_factory=list)
    # The stamps it gets once it's carried out or has its row, by what each is about, for one that a lost cycle
    # must not hold back (a burn alert): a stamp written by the decision stays when the cycle fails after it.
    _due_stamps: dict[str, str] = PrivateAttr(default_factory=dict)
    # For an action that only finishes earlier ones (an alert, for a channel that missed it): when each was
    # raised, by what it's about. Their rows and events stand for this one too.
    _finishes: dict[str, datetime] = PrivateAttr(default_factory=dict)

    @property
    def stamps(self) -> list[str]:
        return self._stamps

    @property
    def due_stamps(self) -> dict[str, str]:
        return self._due_stamps

    @property
    def finishes(self) -> dict[str, datetime]:
        return self._finishes


class AgentLogEntry(BaseModel):
    """A single log entry from an agent's execution cycle."""

    timestamp: str
    level: str  # "debug", "info", "warn", "error"
    message: str
    action_type: str | None = None  # "observe", "reason", "decide", "act", "learn", "complete"
    duration_ms: float | None = None


class RateLimit(BaseModel):
    """Rate limit configuration for an action type."""

    action_type: str
    max_count: int
    window_seconds: int
    timestamps: list[datetime] = Field(default_factory=list)


class ActionTypeExecutionStats(BaseModel):
    """Execution success-rate breakdown for a specific action type.

    "success" here means the act() handler returned without raising —
    the action ran. It is NOT a measure of decision quality (whether the
    agent made the right call); that is an outcome-correlation problem,
    a separate measure.
    """

    action_type: str
    success_rate: float  # 0–100, fraction of actions that did not crash
    total: int
    successful: int


class AgentExecutionStats(BaseModel):
    """Agent execution-success / liveness metrics.

    Pure liveness signal: did `act()` return without raising? A sudden
    drop indicates the agent code is broken. It is NOT decision quality.
    """

    agent_id: str
    overall: float | None  # 0–100; None when sample size is zero
    last_24h: float | None = None
    last_7d: float | None = None
    last_30d: float | None = None
    by_action_type: dict[str, ActionTypeExecutionStats] = Field(default_factory=dict)
    total_actions: int = 0
    successful_actions: int = 0
    sample_size_sufficient: bool = True


class AgentReasoningTrace(BaseModel):
    """Full reasoning trace for a specific agent action."""

    action_id: str
    agent_id: str
    timestamp: str
    llm_provider: str
    llm_model: str
    prompt_messages: list[dict[str, str]]
    prompt_tokens: int
    response_text: str
    response_tokens: int
    latency_ms: float
    observations_summary: str
    analysis_summary: str
    decision_rationale: str


class AgentInfo(BaseModel):
    """Agent summary returned by the API."""

    id: str
    name: str
    description: str
    status: AgentStatus = AgentStatus.STOPPED
    config: AgentConfig = Field(default_factory=AgentConfig)
    last_run: datetime | None = None
    last_heartbeat: datetime | None = None
    actions_today: int = 0
    # Execution-success summary (liveness, not decision quality).
    execution_summary: dict[str, object] | None = None
    recent_actions: list[AgentAction] = Field(default_factory=list)
