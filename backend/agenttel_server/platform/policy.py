"""Policy engine — decides whether an agent action runs, waits for a person, is only
recorded, or is refused.

    action + the agent's policy ──▶ deny list ─────────────▶ DENY
                                    record-only policy ───▶ RECORD_ONLY (reports still run)
                                    a type on no list ────▶ DENY, logged (record-only recorded it a row up)
                                    rate limits, once full ▶ RATE_LIMITED (the caps per tenant, then the rest)
                                    conditions, overrides (an override can say DENY)
                                    safe list / approval list / the agent's policy
                                        ──▶ AUTO_APPROVE | REQUIRE_APPROVAL

Every action type is on one list: safe (always runs), approval (always asks), follows the
agent's policy (runs under auto-approve, asks under require-approval) or denied. A plugin puts
its own on a list with register_action_policy(). A type on none is refused under every policy
but record-only, which records it as what the agent would have done: a tenant's auto-approve never
runs something nobody decided about.

Caps per tenant (``AGENT_ACTION_CAPS``): at most so many actions of a type per agent and tenant
in a sliding hour, counted when one is let through to run or ask. Past it, RATE_LIMITED. The
counts are this process's own.

RECORD_ONLY means: don't run it and don't ask anyone; write one audit row (outcome
``skipped``) saying what the agent would have done (BaseAgent.record_only, and
platform/actions.execute_or_propose for the tools path).

DENY and RATE_LIMITED mean the same, on both paths: don't run it and don't ask anyone; write
one audit row (status ``denied``, "Denied by policy"). The agents' act() returns the action
denied; the action gate raises ActionRefusedError, so the tool call fails with those words.
"""

from __future__ import annotations

import logging
import time as time_module
from collections import defaultdict, deque
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, time
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field

from agenttel_server.models.agent import AgentAction, AgentConfig, AgentPolicy

logger = logging.getLogger(__name__)


class PolicyDecision(str, Enum):
    AUTO_APPROVE = "auto-approve"
    REQUIRE_APPROVAL = "require-approval"
    RECORD_ONLY = "record-only"
    DENY = "deny"
    RATE_LIMITED = "rate-limited"


# The action result of an action only recorded (the agent's policy is record-only).
RECORDED_ONLY_RESULT = "Recorded only: the agent's policy is record-only, so nothing was done"

# Routine reports still run under record-only: they only write the agent's own insights
# (its latest report) and send nothing, so they aren't actions on anyone's systems. Each is
# its owner's alone: a custom agent's rule can name any action type, and what that runs is
# an alert with a notification, not this report. {action type: the agent that owns it}
RUNS_UNDER_RECORD_ONLY = {
    "generate_slo_report": "slo-agent",
    "generate_budget_report": "error-budget-agent",
}


def records_only(action_type: str, agent_policy: str, agent_id: str) -> bool:
    """Whether an action is only recorded, not run or asked about: the agent's policy is
    record-only and the action isn't the agent's own routine report (nor denied: that stays
    a denial). Pure: no rate limit is counted."""
    return (
        agent_policy == AgentPolicy.RECORD_ONLY.value
        and RUNS_UNDER_RECORD_ONLY.get(action_type) != agent_id
        and action_type not in DENIED_ACTIONS
    )


async def saved_agent_config(agent_id: str) -> AgentConfig | None:
    """The current tenant's saved settings for an agent (agent_settings), or None when it
    saved none. Read from storage, so every process (api or worker) sees the same."""
    from agenttel_server.data.storage import storage
    from agenttel_server.platform.context import get_tenant_id

    return (await storage.list_agent_settings(get_tenant_id())).get(agent_id)


async def agent_policy(agent_id: str) -> str:
    """The current tenant's policy for an agent, read from its saved settings (so every
    process sees the same one), or AGENT_DEFAULT_POLICY when it saved none."""
    from agenttel_server.config import settings

    saved = await saved_agent_config(agent_id)
    return saved.policy if saved is not None else settings.agent_default_policy


# ---------------------------------------------------------------------------
# Policy Conditions — ABC + 3 implementations
# ---------------------------------------------------------------------------


class PolicyCondition(BaseModel):
    """Base policy condition with evaluate/description interface.

    Subclasses implement ``evaluate()`` to check whether an action is allowed
    under this condition, and ``description()`` to provide a human-readable
    summary for audit logs.
    """

    condition_type: str
    params: dict[str, object] = Field(default_factory=dict)

    def evaluate(self, action: dict[str, Any], context: dict[str, Any]) -> bool:
        """Evaluate whether the action passes this condition.

        Args:
            action: The action being evaluated (type, target, parameters).
            context: Runtime context (agent_id, service, severity, timestamp).

        Returns:
            True if the action passes this condition, False if denied.
        """
        return True  # base: permissive

    def description(self) -> str:
        """Human-readable description of this condition for audit logs."""
        return f"PolicyCondition({self.condition_type})"


class TimeBasedCondition(PolicyCondition):
    """Restricts actions to specific time windows.

    Example: Only allow deployments during business hours (9am-5pm, weekdays).
    """

    condition_type: str = "time_based"
    params: dict[str, object] = Field(default_factory=lambda: {
        "timezone": "UTC",
        "business_hours_start": 9,
        "business_hours_end": 17,
        "business_days": [0, 1, 2, 3, 4],
    })

    def evaluate(self, action: dict[str, Any], context: dict[str, Any]) -> bool:
        now = datetime.now()
        allowed_days: set[int] = set(self.params.get("business_days", [0, 1, 2, 3, 4]))  # type: ignore[arg-type]
        if now.weekday() not in allowed_days:
            return False

        start_hour = int(self.params.get("business_hours_start", 9))  # type: ignore[arg-type]
        end_hour = int(self.params.get("business_hours_end", 17))  # type: ignore[arg-type]
        allowed_start = time(start_hour, 0)
        allowed_end = time(end_hour, 0)

        current_time = now.time()
        if allowed_start <= allowed_end:
            return allowed_start <= current_time <= allowed_end
        else:
            # Overnight window (e.g., 22:00 to 06:00)
            return current_time >= allowed_start or current_time <= allowed_end

    def description(self) -> str:
        days = self.params.get("business_days", [0, 1, 2, 3, 4])
        days_str = ",".join(str(d) for d in sorted(days))  # type: ignore[arg-type]
        return (
            f"TimeBasedCondition: allowed {self.params.get('business_hours_start', 9)}"
            f"-{self.params.get('business_hours_end', 17)} on days {days_str}"
        )


class SeverityBasedCondition(PolicyCondition):
    """Auto-approve low-severity actions, require approval for critical.

    Severity levels: low, medium, high, critical
    """

    condition_type: str = "severity_based"
    params: dict[str, object] = Field(default_factory=lambda: {
        "auto_approve_severities": ["low", "medium"],
        "require_approval_severities": ["high", "critical"],
    })

    def evaluate(self, action: dict[str, Any], context: dict[str, Any]) -> bool:
        severity = context.get("severity", "medium")
        deny_severities = set(self.params.get("require_approval_severities", ["high", "critical"]))  # type: ignore[arg-type]
        if severity in deny_severities:
            return False
        auto_approve = set(self.params.get("auto_approve_severities", ["low", "medium"]))  # type: ignore[arg-type]
        return severity in auto_approve

    def description(self) -> str:
        return (
            f"SeverityBasedCondition: auto_approve={self.params.get('auto_approve_severities')}, "
            f"require_approval={self.params.get('require_approval_severities')}"
        )


class ServiceBasedCondition(PolicyCondition):
    """Per-service policy overrides.

    Example: payment-api requires approval for ALL actions,
    internal-tools allows auto-approve for most actions.
    """

    condition_type: str = "service_based"
    params: dict[str, object] = Field(default_factory=lambda: {
        "service_policies": {},
        "approval_required_services": [],
        "auto_approve_services": [],
    })

    def evaluate(self, action: dict[str, Any], context: dict[str, Any]) -> bool:
        service = context.get("service", "")
        approval_required = set(self.params.get("approval_required_services", []))  # type: ignore[arg-type]
        if service in approval_required:
            return False  # Requires approval
        auto_approve = set(self.params.get("auto_approve_services", []))  # type: ignore[arg-type]
        if service in auto_approve:
            return True
        # Default: allow (further checks may apply)
        return True

    def description(self) -> str:
        return (
            f"ServiceBasedCondition: require_approval={self.params.get('approval_required_services', [])}, "
            f"auto_approve={self.params.get('auto_approve_services', [])}"
        )


# ---------------------------------------------------------------------------
# Rate Limiting — sliding window tracker
# ---------------------------------------------------------------------------


class PolicyRateLimit(BaseModel):
    """Rate limit configuration for policy evaluation.

    Data model used both for configuration and for the sliding-window
    rate limiter inside PolicyEngine.
    """

    agent_id: str
    action_type: str
    max_per_hour: int = 10
    max_per_day: int = 100
    current_hour_count: int = 0
    current_day_count: int = 0


class SlidingWindowRateLimiter:
    """Sliding-window rate limiter for agent actions.

    Tracks action timestamps per agent and checks against configurable
    max-actions-per-window limits.
    """

    def __init__(self, max_actions: int = 100, window_seconds: int = 3600) -> None:
        self.max_actions = max_actions
        self.window_seconds = window_seconds
        self._action_log: dict[str, list[float]] = defaultdict(list)

    def check(self, agent_id: str) -> tuple:
        """Check if the agent is within rate limits.

        Returns:
            (allowed: bool, remaining: int)
        """
        now = time_module.time()
        cutoff = now - self.window_seconds

        # Clean old entries
        self._action_log[agent_id] = [
            t for t in self._action_log[agent_id] if t > cutoff
        ]

        count = len(self._action_log[agent_id])
        remaining = self.max_actions - count

        if remaining <= 0:
            return False, 0
        return True, remaining

    def record(self, agent_id: str) -> None:
        """Record an action for rate limiting."""
        self._action_log[agent_id].append(time_module.time())

    def reset(self, agent_id: str) -> None:
        """Reset rate limit counters for an agent."""
        self._action_log[agent_id] = []


# ---------------------------------------------------------------------------
# Policy Evaluation result
# ---------------------------------------------------------------------------


class PolicyEvaluation(BaseModel):
    """Result of evaluating an action against all policy conditions."""

    decision: str  # a PolicyDecision value
    reason: str
    conditions_evaluated: list[str] = Field(default_factory=list)
    dry_run: bool = False
    rate_limit_remaining: int | None = None
    requires_approval_from: list[str] | None = None


# ---------------------------------------------------------------------------
# Action classification sets
# ---------------------------------------------------------------------------


# Action types that are always safe to auto-approve. These are the built-in agents' own;
# a plugin declares its own with register_action_policy().
SAFE_ACTIONS = frozenset({
    "observe",
    "query",
    "analyze",
    "propose_slo",
    "skip_slo_proposal",
    "close_freeze_request",
    # A request to lift a freeze: the Error Budget agent's own, budget red again or freeze ended; a person's override
    # or lift through a tool, freeze ended
    "close_lift_request",
    "burn_rate_alert",
    "burn_rate_alert_cleared",  # the burn stopped, or its SLO was removed: the alert's resolve message
    "recommend_target_adjustment",
    "slo_risk_warning",
    "incident_budget_impact",
    "generate_slo_report",
    "recheck_slo_proposals",  # refreshes the evidence on proposals waiting for a person
    # Error budget — informational actions
    "budget_warning",
    "generate_budget_report",
    "recommend_budget_reallocation",
    # The agent measured the budget recover, with what its SLOs count unchanged since the freeze. On a
    # change it asks instead, with lift_deploy_freeze, as a lift asked for through a tool does.
    "lift_deployment_freeze",
})

# Action types that always require approval, whichever agent asks. The first two are guard
# rails: no built-in agent raises them, and they keep their approval for any agent that does.
APPROVAL_REQUIRED = frozenset({
    "modify_config",
    "delete_slo",
    "override_deployment_freeze",
    # Action-gate actions (platform/actions.py) — require approval (medium/high risk)
    "create_slo",
    "adjust_slo_target",
    # /mcp or chat, with nothing measured; and the Error Budget agent's own ask, on a change in what the
    # service's SLOs count since the freeze. Its lift by itself is lift_deployment_freeze.
    "lift_deploy_freeze",
})

# Action types the agent's policy decides: they run under auto-approve and ask a person under
# require-approval.
FOLLOWS_AGENT_POLICY = frozenset({
    "enforce_deployment_freeze",
    "enforce_deploy_freeze",  # a request saved before the tool raised enforce_deployment_freeze
    # A custom agent's alerts (agents/custom/registry.py): a rule naming any other type is refused
    "custom_alert",
    "alert_oncall",
    # A call to a tool of an external MCP server (mcp/external_agent.py): its tools say nothing
    # about what they change
    "call_external_tool",
})

# Action types that are never allowed
DENIED_ACTIONS = frozenset({
    "delete_service",
    "drop_data",
})

_plugin_safe: set[str] = set()
_plugin_approval_required: set[str] = set()
_plugin_follows_policy: set[str] = set()
# Plugins' default caps per tenant for their own types (register_action_policy(caps=))
_plugin_caps: dict[str, int] = {}


def register_action_policy(
    *,
    safe: Iterable[str] = (),
    approval_required: Iterable[str] = (),
    follows_policy: Iterable[str] = (),
    caps: Mapping[str, int] | None = None,
) -> None:
    """Declare a plugin's own action types, from its ``register(ctx)``: ``safe`` always run,
    ``approval_required`` always ask, ``follows_policy`` run or ask as the agent's policy says.
    A type on no list is refused (record-only records it as would-have). ``caps``: the plugin's default caps per tenant for its own types
    (``type: count`` an hour), each kept unless ``AGENT_ACTION_CAPS`` names the type or is empty.

    A plugin can't loosen what the core decides: naming a type already on another list, or
    a denied one in any, raises, which stops startup. So does a cap for a type it doesn't list.
    """
    lists = {"safe": set(safe), "approval": set(approval_required), "follows": set(follows_policy)}
    known = {
        "safe": SAFE_ACTIONS | _plugin_safe,
        "approval": APPROVAL_REQUIRED | _plugin_approval_required,
        "follows": FOLLOWS_AGENT_POLICY | _plugin_follows_policy,
    }
    for name, types in lists.items():
        others = set(DENIED_ACTIONS)
        for other in lists:
            if other != name:
                others |= known[other] | lists[other]
        clash = sorted(types & others)
        if clash:
            raise ValueError(f"Action types already decided another way: {', '.join(clash)}")
    unlisted = sorted(set(caps or {}) - lists["safe"] - lists["approval"] - lists["follows"])
    if unlisted:
        raise ValueError(f"Caps for action types this plugin doesn't list: {', '.join(unlisted)}")
    _plugin_safe.update(lists["safe"])
    _plugin_approval_required.update(lists["approval"])
    _plugin_follows_policy.update(lists["follows"])
    if caps:
        _plugin_caps.update({action_type: count for action_type, count in caps.items() if count > 0})
        _apply_caps()


def _is_safe(action_type: str) -> bool:
    return action_type in SAFE_ACTIONS or action_type in _plugin_safe


def _requires_approval(action_type: str) -> bool:
    return action_type in APPROVAL_REQUIRED or action_type in _plugin_approval_required


def _follows_policy(action_type: str) -> bool:
    return action_type in FOLLOWS_AGENT_POLICY or action_type in _plugin_follows_policy


def is_registered(action_type: str) -> bool:
    """Whether some list decides ``action_type``: one on none is refused (PolicyEngine.evaluate)."""
    return (
        _is_safe(action_type) or _requires_approval(action_type) or _follows_policy(action_type)
        or action_type in DENIED_ACTIONS
    )


def refused_for_good(action_type: str) -> bool:
    """Of a type the gate refused, whether trying it again is no use: it's on the deny list, on no list with no
    override, or its override says DENY. Any other refusal is a rate limit's, and the caps per tenant empty with
    time, so the same action can go through later (platform/retry.py). An override that says RATE_LIMITED reads the
    same here, though it stays until someone changes it. Read-only: evaluating an action to find out would count it."""
    if action_type in DENIED_ACTIONS:
        return True
    override = policy_engine._overrides.get(action_type)
    if override is not None:
        return override == PolicyDecision.DENY
    return not is_registered(action_type)


# Why a type on no list was refused: its row's reason, and the log's.
UNREGISTERED_REASON = "No policy list names this action type, so it's refused"


# ---------------------------------------------------------------------------
# Caps per tenant: so many actions of a type per agent and tenant in an hour
# ---------------------------------------------------------------------------


def parse_action_caps(text: str) -> dict[str, int]:
    """``AGENT_ACTION_CAPS``: comma-separated ``type=count`` pairs, each a count per hour. A count of
    0, or a pair that can't be read, sets no cap for that type (a bad pair is logged)."""
    return {name: count for name, count in _read_caps(text).items() if count > 0}


def _read_caps(text: str) -> dict[str, int]:
    """Every type ``AGENT_ACTION_CAPS`` names, with its count: 0 for none (which also drops a plugin's)."""
    caps: dict[str, int] = {}
    for pair in (text or "").split(","):
        pair = pair.strip()
        if not pair:
            continue
        name, _, count = pair.partition("=")
        try:
            value = int(count)
        except ValueError:
            logger.warning("AGENT_ACTION_CAPS: can't read %r, so it sets no cap", pair)
            continue
        if name.strip() and value >= 0:
            caps[name.strip()] = value
    return caps


class TenantActionCaps:
    """At most ``caps[type]`` actions of a type per (tenant, agent) in a sliding ``window_seconds``.
    ``clock``: seconds, monotonic (a test passes its own)."""

    def __init__(
        self, caps: dict[str, int], window_seconds: float = 3600.0, clock: Callable[[], float] = time_module.monotonic,
    ) -> None:
        self.caps = dict(caps)
        self.window_seconds = window_seconds
        self._clock = clock
        self._taken: dict[tuple[str, str, str], deque[float]] = defaultdict(deque)

    def _recent(self, key: tuple[str, str, str]) -> deque[float]:
        times = self._taken[key]
        cutoff = self._clock() - self.window_seconds
        while times and times[0] <= cutoff:
            times.popleft()
        return times

    def full(self, tenant_id: str, agent_id: str, action_type: str) -> bool:
        cap = self.caps.get(action_type)
        return cap is not None and len(self._recent((tenant_id, agent_id, action_type))) >= cap

    def take(self, tenant_id: str, agent_id: str, action_type: str) -> None:
        if action_type in self.caps:
            self._recent((tenant_id, agent_id, action_type)).append(self._clock())


# ---------------------------------------------------------------------------
# Policy Engine
# ---------------------------------------------------------------------------


class PolicyEngine:
    """Evaluates whether an agent action is allowed.

    Decision hierarchy:
      1. Denied actions are always blocked
      2. Under the record-only policy every other action is only recorded
         (routine reports excepted), before any rate limit counts it
      3. A type no list decides is denied, whatever the agent's policy
      4. Rate limits checked (the caps per tenant, sliding window, legacy per-key)
      5. Registered conditions evaluated
      6. Action-specific rules override the lists
      7. The agent's policy decides a type that follows it

    Conditions and the sliding-window rate limiter only activate when
    registered — an engine with no conditions behaves identically to
    the original implementation.
    """

    def __init__(self) -> None:
        self._overrides: dict[str, PolicyDecision] = {}
        self._rate_limits: dict[str, PolicyRateLimit] = {}
        self._conditions: list[PolicyCondition] = []
        self._sliding_rate_limiter: SlidingWindowRateLimiter | None = None
        self._tenant_caps: TenantActionCaps | None = None

    # -- Configuration helpers ------------------------------------------------

    def set_override(self, action_type: str, decision: PolicyDecision) -> None:
        self._overrides[action_type] = decision

    def add_rate_limit(self, rate_limit: PolicyRateLimit) -> None:
        """Add a rate limit for an agent/action_type combination."""
        key = f"{rate_limit.agent_id}:{rate_limit.action_type}"
        self._rate_limits[key] = rate_limit

    def add_condition(self, condition: PolicyCondition) -> None:
        """Register a policy condition."""
        self._conditions.append(condition)

    def set_rate_limit(self, max_actions: int, window_seconds: int) -> None:
        """Configure a global sliding-window rate limiter for agent actions."""
        self._sliding_rate_limiter = SlidingWindowRateLimiter(max_actions, window_seconds)

    def set_tenant_caps(self, caps: TenantActionCaps | None) -> None:
        """The caps per tenant, agent and action type (``AGENT_ACTION_CAPS``); None for none."""
        self._tenant_caps = caps

    @property
    def tenant_caps(self) -> TenantActionCaps | None:
        return self._tenant_caps

    # -- Evaluation -----------------------------------------------------------

    def evaluate(self, action: AgentAction, agent_default: str) -> PolicyDecision:
        """Determine if an action should be auto-approved, require approval, only be
        recorded, or be denied (evaluate_full, without its reasons)."""
        return PolicyDecision(self._evaluate(action, agent_default, None).decision)

    def evaluate_full(
        self,
        action: AgentAction,
        agent_default: str,
        context: dict[str, Any] | None = None,
    ) -> PolicyEvaluation:
        """The decision, with what was checked and why.

        One path decides for every caller (the agents' gate and the tools' action gate). An action
        let through to run or ask counts against its rate limits; a refused one doesn't.
        """
        return self._evaluate(action, agent_default, context)

    def _evaluate(
        self, action: AgentAction, agent_default: str, context: dict[str, Any] | None,
    ) -> PolicyEvaluation:
        conditions_evaluated: list[str] = []
        ctx = {"agent_id": action.agent_id, **(context or {})}

        # 1. Deny list
        if action.action_type in DENIED_ACTIONS:
            logger.warning("Action %s denied by policy", action.action_type)
            return PolicyEvaluation(
                decision=PolicyDecision.DENY.value,
                reason=f"Action '{action.action_type}' is on the deny list",
                conditions_evaluated=conditions_evaluated,
            )

        # 1b. Record-only: nothing runs, nobody is asked
        if records_only(action.action_type, agent_default, action.agent_id):
            return PolicyEvaluation(
                decision=PolicyDecision.RECORD_ONLY.value,
                reason="The agent's policy is record-only",
                conditions_evaluated=conditions_evaluated,
            )

        # 1c. A type no list (nor an override) decides is refused under every other policy (record-only
        # recorded it above, as would-have)
        if not is_registered(action.action_type) and action.action_type not in self._overrides:
            logger.warning(
                "Action %s of %s denied: %s", action.action_type, action.agent_id, UNREGISTERED_REASON,
            )
            return PolicyEvaluation(
                decision=PolicyDecision.DENY.value,
                reason=UNREGISTERED_REASON,
                conditions_evaluated=conditions_evaluated,
            )

        # 2. The caps per tenant. One that only finishes earlier actions (an alert again, for a channel that missed
        # it) was counted with them, so a channel that stays down uses up nothing.
        tenant_id = action.tenant_id
        caps = None if action.finishes else self._tenant_caps
        if caps is not None and action.action_type in caps.caps:
            conditions_evaluated.append(f"tenant_cap:{action.action_type}")
            if caps.full(tenant_id, action.agent_id, action.action_type):
                logger.warning(
                    "Action %s of %s rate-limited: %d an hour for tenant %s",
                    action.action_type, action.agent_id, caps.caps[action.action_type], tenant_id,
                )
                return PolicyEvaluation(
                    decision=PolicyDecision.RATE_LIMITED.value,
                    reason=f"At most {caps.caps[action.action_type]} '{action.action_type}' an hour",
                    conditions_evaluated=conditions_evaluated,
                    rate_limit_remaining=0,
                )

        # 3. Sliding-window rate limit
        rate_limit_remaining: int | None = None
        agent_id = str(ctx.get("agent_id", action.agent_id))
        if self._sliding_rate_limiter is not None:
            allowed, remaining = self._sliding_rate_limiter.check(agent_id)
            conditions_evaluated.append("sliding_window_rate_limit")
            rate_limit_remaining = remaining
            if not allowed:
                logger.warning("Agent %s exceeded sliding-window rate limit", agent_id)
                return PolicyEvaluation(
                    decision=PolicyDecision.RATE_LIMITED.value,
                    reason=f"Agent {agent_id} exceeded sliding-window rate limit",
                    conditions_evaluated=conditions_evaluated,
                    rate_limit_remaining=0,
                )

        # 4. Legacy per-key rate limit
        rl_key = f"{action.agent_id}:{action.action_type}"
        rl = self._rate_limits.get(rl_key)
        if rl is not None:
            conditions_evaluated.append(f"rate_limit:{rl_key}")
            if rl.current_hour_count >= rl.max_per_hour or rl.current_day_count >= rl.max_per_day:
                logger.warning("Action %s rate-limited for agent %s", action.action_type, action.agent_id)
                return PolicyEvaluation(
                    decision=PolicyDecision.RATE_LIMITED.value,
                    reason=f"Action '{action.action_type}' rate-limited for agent {action.agent_id}",
                    conditions_evaluated=conditions_evaluated,
                    rate_limit_remaining=0,
                )

        # 5. Evaluate registered conditions
        action_dict = {"type": action.action_type, "params": action.params}
        for condition in self._conditions:
            conditions_evaluated.append(condition.description())
            if not condition.evaluate(action_dict, ctx):
                logger.info(
                    "Action %s denied by condition: %s", action.action_type, condition.description(),
                )
                return PolicyEvaluation(
                    decision=PolicyDecision.REQUIRE_APPROVAL.value,
                    reason=f"Denied by condition: {condition.description()}",
                    conditions_evaluated=conditions_evaluated,
                    rate_limit_remaining=rate_limit_remaining,
                )

        # 6. Overrides / safe / approval-required / the agent's policy
        decision = self._resolve_action_decision(action, agent_default)

        # 7. Let through to run or ask: it counts
        if decision in (PolicyDecision.AUTO_APPROVE, PolicyDecision.REQUIRE_APPROVAL):
            if self._sliding_rate_limiter is not None:
                self._sliding_rate_limiter.record(agent_id)
            if caps is not None:
                caps.take(tenant_id, action.agent_id, action.action_type)

        requires_approval_from: list[str] | None = None
        if decision == PolicyDecision.REQUIRE_APPROVAL:
            requires_approval_from = ["team-lead", "on-call"]

        return PolicyEvaluation(
            decision=decision.value,
            reason=f"Action '{action.action_type}' evaluated to {decision.value}",
            conditions_evaluated=conditions_evaluated,
            rate_limit_remaining=rate_limit_remaining,
            requires_approval_from=requires_approval_from,
        )

    def _resolve_action_decision(
        self, action: AgentAction, agent_default: str,
    ) -> PolicyDecision:
        """The decision of a registered type: an override, its list, or (for one that follows it) the agent's policy."""
        if action.action_type in self._overrides:
            return self._overrides[action.action_type]
        if _is_safe(action.action_type):
            return PolicyDecision.AUTO_APPROVE
        if _requires_approval(action.action_type):
            return PolicyDecision.REQUIRE_APPROVAL
        if agent_default == "auto-approve":
            return PolicyDecision.AUTO_APPROVE
        return PolicyDecision.REQUIRE_APPROVAL


# What AGENT_ACTION_CAPS said, as the engine's caps were last set from it
_caps_setting: str = ""


def _apply_caps() -> None:
    """The engine's caps: the setting's, plus each plugin's for a type the setting doesn't name. An empty
    setting sets none at all. Counts already taken are kept."""
    named = _read_caps(_caps_setting)
    caps = {name: count for name, count in named.items() if count > 0}
    if _caps_setting.strip():
        caps.update({name: count for name, count in _plugin_caps.items() if name not in named})
    current = policy_engine.tenant_caps
    if not caps:
        policy_engine.set_tenant_caps(None)
    elif current is None:
        policy_engine.set_tenant_caps(TenantActionCaps(caps))
    else:
        current.caps = caps


def configure_tenant_caps(text: str | None = None) -> None:
    """Set the engine's caps per tenant from ``AGENT_ACTION_CAPS`` (or ``text``), at startup."""
    from agenttel_server.config import settings

    global _caps_setting
    _caps_setting = settings.agent_action_caps if text is None else text
    policy_engine.set_tenant_caps(None)
    _apply_caps()
    caps = policy_engine.tenant_caps
    if caps is not None:
        logger.info(
            "Agent action caps per tenant, an hour: %s", ", ".join(f"{k}={v}" for k, v in sorted(caps.caps.items())),
        )


# Singleton, with the caps per tenant set from the settings
policy_engine = PolicyEngine()
configure_tenant_caps()
