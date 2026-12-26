"""LLM usage tracking — records every LLM call to the database.

Uses a ContextVar to propagate the calling agent's ID without
threading it through every function signature.

Also tracks optimization metrics in process memory: cache hits, skipped
cycles, heuristic fallbacks, and each agent's tokens per hour and day.
check_budget() compares those with the LLM_BUDGET_PER_AGENT_* settings before
every background call (get_provider_for_scope): an agent past its token budget
runs on its rules until the hour or the day is over. The counts are this
process's, for every tenant, as the key they're spent on is the install's.
Chat has the same budgets for each tenant (hold_chat_tokens, which holds each
call's estimate while it runs), so one tenant's questions can't spend the key
for everyone.
"""

from __future__ import annotations

import contextvars
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Literal

from ulid import ULID

from agenttel_server.platform.agent_cycle import current_cycle_id
from agenttel_server.platform.llm.cost import compute_cost

logger = logging.getLogger(__name__)

# ContextVar set by BaseAgent before making LLM calls
_current_agent_id: contextvars.ContextVar[str] = contextvars.ContextVar(
    "llm_agent_id", default="unknown",
)

# Per-request token accumulator — reset at the start of a chat request and
# read at decision-record time. Using a list to hold the running total works
# around ContextVar's value-semantics for mutable updates across coroutines.
_request_tokens: contextvars.ContextVar[list[int]] = contextvars.ContextVar(
    "llm_request_tokens", default=[0],  # noqa: B039
)


def set_current_agent(agent_id: str) -> None:
    """Set the current agent ID for LLM usage attribution."""
    _current_agent_id.set(agent_id)


def get_current_agent() -> str:
    """Get the current agent ID."""
    return _current_agent_id.get("unknown")


def reset_request_tokens() -> None:
    """Reset the per-request token accumulator to 0.

    Call at the start of a chat request so the tokens attributed to one
    conversation don't leak into the next.
    """
    _request_tokens.set([0])


def add_request_tokens(count: int) -> None:
    """Add to the per-request token accumulator.

    Called by each interactive LLM call site after provider.complete().
    """
    if count <= 0:
        return
    acc = _request_tokens.get([0])
    if not acc:
        acc = [0]
        _request_tokens.set(acc)
    acc[0] += count


def get_request_tokens() -> int:
    """Read the accumulated token count for the current request."""
    acc = _request_tokens.get([0])
    return acc[0] if acc else 0


def track_response_tokens(response) -> None:
    """Extract total tokens from an LLM response object and add to the request accumulator.

    Safe to call with any response shape — tolerates missing usage data.
    Use at every provider.complete() call site in an interactive request.
    """
    try:
        usage = getattr(response, "usage", None)
        if not usage:
            return
        if isinstance(usage, dict):
            tokens = (usage.get("input_tokens", 0) or 0) + (
                usage.get("output_tokens", 0) or 0
            )
        else:
            tokens = (
                getattr(usage, "input_tokens", 0) or 0
            ) + (getattr(usage, "output_tokens", 0) or 0)
        add_request_tokens(tokens)
    except Exception:  # noqa: BLE001 — never crash on telemetry
        pass


# ---------------------------------------------------------------------------
# Last successful call (in memory, for the LLM status; reset on restart)
# ---------------------------------------------------------------------------

_last_success_at: datetime | None = None


def note_llm_success(at: datetime | None = None) -> None:
    """Record that a provider call just succeeded. No I/O."""
    global _last_success_at
    _last_success_at = at or datetime.now(timezone.utc)


def last_llm_success_at() -> datetime | None:
    """When a provider call last succeeded in this process, or None."""
    return _last_success_at


# ---------------------------------------------------------------------------
# Optimization metrics tracking
# ---------------------------------------------------------------------------

@dataclass
class OptimizationMetrics:
    """Tracks token optimization effectiveness per agent."""

    # Cache metrics
    prompt_cache_hits: int = 0
    prompt_cache_misses: int = 0
    response_cache_hits: int = 0
    response_cache_misses: int = 0

    # Cycle metrics
    cycles_total: int = 0
    cycles_skipped_fingerprint: int = 0  # observation unchanged
    cycles_heuristic_only: int = 0  # heuristics sufficient, no LLM call
    cycles_llm_called: int = 0  # LLM was actually called

    # Token metrics
    tokens_sent: int = 0
    tokens_saved_by_filtering: int = 0  # estimated savings from smart filtering
    tokens_saved_by_cache: int = 0  # saved by prompt/response caching

    # Budget tracking
    hourly_tokens: dict[str, int] = field(default_factory=dict)  # hour_key → tokens
    daily_tokens: dict[str, int] = field(default_factory=dict)  # day_key → tokens


# Per-agent optimization metrics
_agent_metrics: dict[str, OptimizationMetrics] = {}


def get_agent_metrics(agent_id: str) -> OptimizationMetrics:
    """Get or create optimization metrics for an agent."""
    if agent_id not in _agent_metrics:
        _agent_metrics[agent_id] = OptimizationMetrics()
    return _agent_metrics[agent_id]


def record_cycle_skip(agent_id: str) -> None:
    """Record that a cycle was skipped due to fingerprint match."""
    m = get_agent_metrics(agent_id)
    m.cycles_total += 1
    m.cycles_skipped_fingerprint += 1


def record_heuristic_only(agent_id: str) -> None:
    """Record that heuristics were sufficient (no LLM call needed)."""
    m = get_agent_metrics(agent_id)
    m.cycles_total += 1
    m.cycles_heuristic_only += 1


def record_llm_call(agent_id: str, input_tokens: int, output_tokens: int) -> None:
    """Record that an LLM call was made."""
    m = get_agent_metrics(agent_id)
    m.cycles_total += 1
    m.cycles_llm_called += 1
    m.tokens_sent += input_tokens + output_tokens

    # Track hourly and daily budgets
    now = datetime.now(timezone.utc)
    hour_key = now.strftime("%Y-%m-%d-%H")
    day_key = now.strftime("%Y-%m-%d")
    total = input_tokens + output_tokens
    m.hourly_tokens[hour_key] = m.hourly_tokens.get(hour_key, 0) + total
    m.daily_tokens[day_key] = m.daily_tokens.get(day_key, 0) + total


def record_cache_hit(agent_id: str, cache_type: str = "prompt") -> None:
    """Record a cache hit (prompt or response cache)."""
    m = get_agent_metrics(agent_id)
    if cache_type == "prompt":
        m.prompt_cache_hits += 1
    else:
        m.response_cache_hits += 1


# The (agent, hour or day) each over-budget warning was logged for: once each, not on every call refused.
_budget_spent_logged: set[tuple[str, str]] = set()


def check_budget(agent_id: str) -> bool:
    """Check if the agent is within its token budget: the tokens its calls used this
    clock hour and this UTC day, against LLM_BUDGET_PER_AGENT_HOURLY and _DAILY (0 = no limit).

    Returns True if the agent can make another LLM call, False if budget is exceeded.
    The first refusal in each hour or day is logged.
    """
    try:
        from agenttel_server.config import settings
    except Exception:
        return True

    hourly_budget = settings.llm_budget_per_agent_hourly
    daily_budget = settings.llm_budget_per_agent_daily

    if hourly_budget == 0 and daily_budget == 0:
        return True  # Unlimited

    m = get_agent_metrics(agent_id)
    now = datetime.now(timezone.utc)

    if hourly_budget > 0:
        hour_key = now.strftime("%Y-%m-%d-%H")
        hourly_used = m.hourly_tokens.get(hour_key, 0)
        if hourly_used >= hourly_budget:
            if (agent_id, hour_key) not in _budget_spent_logged:
                _budget_spent_logged.add((agent_id, hour_key))
                logger.warning(
                    "Agent %s exceeded hourly token budget: %d/%d",
                    agent_id, hourly_used, hourly_budget,
                )
            return False

    if daily_budget > 0:
        day_key = now.strftime("%Y-%m-%d")
        daily_used = m.daily_tokens.get(day_key, 0)
        if daily_used >= daily_budget:
            if (agent_id, day_key) not in _budget_spent_logged:
                _budget_spent_logged.add((agent_id, day_key))
                logger.warning(
                    "Agent %s exceeded daily token budget: %d/%d",
                    agent_id, daily_used, daily_budget,
                )
            return False

    return True


# ---------------------------------------------------------------------------
# Chat's token budget, per tenant
# ---------------------------------------------------------------------------

# The agent id chat's calls are recorded under (llm_usage, the stats above).
CHAT_AGENT_ID = "chat"

# Each tenant's chat tokens in this process: tenant -> {hour or day key: tokens}. Only the current
# hour's and day's are kept.
_chat_tokens: dict[str, dict[str, int]] = {}

# Each tenant's estimates for its chat calls still running: counted as spent until each call ends, so
# questions asked at once can't all pass the check before any of them is counted.
_chat_held: dict[str, int] = {}


def _hour_and_day(now: datetime | None = None) -> tuple[str, str]:
    now = now or datetime.now(timezone.utc)
    return "h" + now.strftime("%Y-%m-%d-%H"), "d" + now.strftime("%Y-%m-%d")


def add_chat_tokens(tenant_id: str, tokens: int) -> None:
    """Count tokens a tenant's chat question used against its hourly and daily budget."""
    if tokens <= 0:
        return
    hour, day = _hour_and_day()
    counts = {key: n for key, n in _chat_tokens.get(tenant_id, {}).items() if key in (hour, day)}
    counts[hour] = counts.get(hour, 0) + tokens
    counts[day] = counts.get(day, 0) + tokens
    _chat_tokens[tenant_id] = counts


ChatRoom = Literal["held", "spent", "short", "busy"]


def hold_chat_tokens(tenant_id: str, estimate: int) -> ChatRoom:
    """Take ``estimate`` tokens of the tenant's chat budget for a call about to start, if they fit.

    They fit when the tokens used this clock hour and this UTC day, the estimates of the calls still
    running, and this one together stay within LLM_BUDGET_PER_AGENT_HOURLY and _DAILY (0 = no limit),
    the budgets each agent has. Each tenant's chat is one budget, as each agent is; the counts are this
    process's. The check and the hold run with no await between them, so of questions asked at once only
    those the budget has room for get a call.

    "held": every "held" is followed by ``settle_chat_tokens`` with the same estimate when the call ends,
    however it ends. "spent": the tokens used have reached the budget; logged once an hour or day.
    "short": they haven't, but what's left is less than this call's estimate. "busy": there would be room
    once the calls running end. Only "spent" is logged.
    """
    from agenttel_server.config import settings

    estimate = max(estimate, 0)
    hour, day = _hour_and_day()
    counts = _chat_tokens.get(tenant_id, {})
    held = _chat_held.get(tenant_id, 0)
    short = busy = False
    for key, budget in ((hour, settings.llm_budget_per_agent_hourly), (day, settings.llm_budget_per_agent_daily)):
        if budget <= 0:
            continue
        used = counts.get(key, 0)
        if used >= budget:
            if (f"chat:{tenant_id}", key) not in _budget_spent_logged:
                _budget_spent_logged.add((f"chat:{tenant_id}", key))
                logger.warning(
                    "Tenant %s's chat used its %s LLM token budget: %d/%d",
                    tenant_id, "hourly" if key == hour else "daily", used, budget,
                )
            return "spent"
        if used + estimate > budget:
            short = True
        elif used + held + estimate > budget:
            busy = True
    if short:
        return "short"
    if busy:
        return "busy"
    _chat_held[tenant_id] = held + estimate
    return "held"


def settle_chat_tokens(tenant_id: str, estimate: int, used: int) -> None:
    """End a held call: give back its estimate and count the tokens it used (0 for a call that failed)."""
    left = _chat_held.get(tenant_id, 0) - max(estimate, 0)
    if left > 0:
        _chat_held[tenant_id] = left
    else:
        _chat_held.pop(tenant_id, None)
    add_chat_tokens(tenant_id, used)


def chat_tokens_held(tenant_id: str) -> int:
    """The estimates the tenant's chat calls still running hold."""
    return _chat_held.get(tenant_id, 0)


def reset_chat_tokens() -> None:
    """Forget every tenant's chat tokens (tests)."""
    _chat_tokens.clear()
    _chat_held.clear()


def response_tokens(response) -> int:
    """Input plus output tokens of an LLM response; 0 when it carries no usage."""
    usage = getattr(response, "usage", None) or {}
    if isinstance(usage, dict):
        return int(usage.get("input_tokens", 0) or 0) + int(usage.get("output_tokens", 0) or 0)
    return int(getattr(usage, "input_tokens", 0) or 0) + int(getattr(usage, "output_tokens", 0) or 0)


def get_all_optimization_stats() -> dict[str, dict]:
    """Get optimization statistics for all agents.

    Returns a dict of agent_id → stats suitable for the LLM Usage dashboard.
    """
    result = {}
    for agent_id, m in _agent_metrics.items():
        total_cycles = m.cycles_total or 1
        result[agent_id] = {
            "cycles_total": m.cycles_total,
            "cycles_skipped_pct": round(m.cycles_skipped_fingerprint / total_cycles * 100, 1),
            "cycles_heuristic_pct": round(m.cycles_heuristic_only / total_cycles * 100, 1),
            "cycles_llm_pct": round(m.cycles_llm_called / total_cycles * 100, 1),
            "prompt_cache_hit_rate": round(
                m.prompt_cache_hits / max(m.prompt_cache_hits + m.prompt_cache_misses, 1) * 100, 1
            ),
            "response_cache_hit_rate": round(
                m.response_cache_hits / max(m.response_cache_hits + m.response_cache_misses, 1) * 100, 1
            ),
            "total_tokens_sent": m.tokens_sent,
        }
    return result


# ---------------------------------------------------------------------------
# Core recording function
# ---------------------------------------------------------------------------

async def record_llm_usage(
    *,
    agent_id: str | None = None,
    model: str,
    provider: str,
    input_tokens: int,
    output_tokens: int,
    latency_ms: float,
    success: bool = True,
    action_type: str = "",
    cache_creation_input_tokens: int = 0,
    cache_read_input_tokens: int = 0,
    cycle_id: str | None = None,
) -> None:
    """Record a single LLM call to the database.

    This is called as a fire-and-forget task after each LLM call.
    Failures are logged but never propagated. ``cycle_id``: the agent cycle that made it, by default the one
    running (platform/agent_cycle.py).
    """
    try:
        from agenttel_server.data.storage import storage

        aid = agent_id or _current_agent_id.get("unknown")
        cost = compute_cost(model, input_tokens, output_tokens)

        # Track optimization metrics
        record_llm_call(aid, input_tokens, output_tokens)
        if cache_read_input_tokens > 0:
            record_cache_hit(aid, "prompt")

        await storage.save_llm_usage({
            "id": str(ULID()),
            "agent_id": aid,
            "action_type": action_type,
            "model": model,
            "provider": provider,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
            "cost_usd": cost,
            "latency_ms": latency_ms,
            "success": success,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "cycle_id": cycle_id or current_cycle_id(),
        })
    except Exception:
        logger.debug("Failed to record LLM usage", exc_info=True)
