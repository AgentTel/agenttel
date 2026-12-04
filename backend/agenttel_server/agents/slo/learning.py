"""SLO Agent outcome learning — tracks proposal outcomes and breach patterns."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from agenttel_server.agents.memory import AgentMemory

# ---------------------------------------------------------------------------
# Proposal outcome tracking
# ---------------------------------------------------------------------------

# A proposal saved for a person to decide on, which nobody has decided on yet.
PROPOSED = "proposed"
# A person's decisions on a proposal. Only these say whether proposals are accepted.
ACCEPTED, REJECTED, MODIFIED = "accepted", "rejected", "modified"
DECIDED = frozenset({ACCEPTED, REJECTED, MODIFIED})
# What learn() wrote for every proposal it saved before "proposed" existed. Saving one is policy
# letting the agent put it in front of a person, not a person's decision, and nothing else ever
# wrote this word: an entry with it is read as proposed.
_SAVED_BEFORE = "approved"


def _outcome(entry: dict) -> str:
    outcome = str(entry.get("outcome", ""))
    return PROPOSED if outcome == _SAVED_BEFORE else outcome


def track_proposal_outcome(
    memory: AgentMemory,
    proposal: dict,
    outcome: str,
) -> None:
    """Record SLO proposal outcome for learning.

    Tracks what became of the agent's proposals per SLO type and service tier,
    so the agent can adjust future proposal parameters on a person's decisions.

    Args:
        memory: The agent's persistent memory.
        proposal: Dict with at least 'type' (slo_type) and 'tier' fields.
        outcome: ``PROPOSED`` when the proposal is saved for a person, or a
            person's decision: ``ACCEPTED``, ``REJECTED`` or ``MODIFIED``.
    """
    outcomes_store = memory.get("proposal_outcomes", [])
    if not isinstance(outcomes_store, list):
        outcomes_store = []

    entry = {
        "slo_type": proposal.get("type", proposal.get("slo_type", "unknown")),
        "tier": proposal.get("tier", "standard"),
        "service": proposal.get("service", ""),
        "operation": proposal.get("operation", ""),
        "target": proposal.get("target", 0),
        "headroom_pct": proposal.get("headroom_pct", 0),
        "outcome": outcome,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }

    outcomes_store.append(entry)
    # Keep last 500 outcomes
    if len(outcomes_store) > 500:
        outcomes_store = outcomes_store[-500:]

    # Use set_sync for in-memory write; caller should persist via save().
    memory.set_sync("proposal_outcomes", outcomes_store)


def get_proposal_stats(memory: AgentMemory) -> dict:
    """Get proposal acceptance statistics from memory.

    Returns a summary of proposal outcomes broken down by SLO type and
    service tier, plus recommendations for headroom adjustments. Acceptance
    and the headroom advice count only a person's decisions (``DECIDED``):
    with none, there is no acceptance rate (None) and no advice.
    """
    outcomes = memory.get("proposal_outcomes", [])
    if not isinstance(outcomes, list) or not outcomes:
        return {
            "total_proposals": 0,
            "decided_proposals": 0,
            "acceptance_rate": None,
            "by_type": {},
            "by_tier": {},
            "should_adjust_headroom": False,
            "recommended_headroom_adjustment": 0.0,
        }

    total = len(outcomes)
    decided_outcomes = [_outcome(o) for o in outcomes if _outcome(o) in DECIDED]
    decided = len(decided_outcomes)
    accepted = decided_outcomes.count(ACCEPTED)
    acceptance_rate = round(accepted / decided, 4) if decided > 0 else None

    def breakdown(field: str, default: str) -> dict[str, dict[str, int]]:
        counts: dict[str, dict[str, int]] = {}
        for o in outcomes:
            row = counts.setdefault(o.get(field, default), {"total": 0, "decided": 0, "accepted": 0})
            row["total"] += 1
            row["decided"] += int(_outcome(o) in DECIDED)
            row["accepted"] += int(_outcome(o) == ACCEPTED)
        return counts

    # Headroom adjustment recommendation, on a person's decisions only
    # If acceptance rate is low, targets may be too tight (increase headroom)
    # If acceptance rate is high and many are modified, headroom may be too loose
    should_adjust = False
    adjustment = 0.0

    if decided >= 5:  # Need enough decisions to make a recommendation
        rejected = decided_outcomes.count(REJECTED)
        modified = decided_outcomes.count(MODIFIED)
        rejection_rate = rejected / decided

        if rejection_rate > 0.4:
            # Many rejections: targets too tight or too loose
            should_adjust = True
            adjustment = 0.10  # Suggest 10% more headroom
        elif rejection_rate < 0.1 and modified / decided > 0.3:
            # Few rejections but many modifications: headroom slightly off
            should_adjust = True
            adjustment = -0.05  # Suggest 5% less headroom (tighter)
        elif acceptance_rate is not None and acceptance_rate > 0.9 and decided >= 10:
            # Very high acceptance: could potentially tighten
            should_adjust = True
            adjustment = -0.03  # Suggest 3% tighter

    return {
        "total_proposals": total,
        "decided_proposals": decided,
        "acceptance_rate": acceptance_rate,
        "by_type": breakdown("slo_type", "unknown"),
        "by_tier": breakdown("tier", "standard"),
        "should_adjust_headroom": should_adjust,
        "recommended_headroom_adjustment": round(adjustment, 4),
    }


# ---------------------------------------------------------------------------
# SLO breach tracking
# ---------------------------------------------------------------------------


def track_slo_breach(
    memory: AgentMemory,
    slo_id: str,
    breach_details: dict,
) -> None:
    """Record an SLO breach event.

    If breaches occur within 7 days of SLO creation, the target was likely
    set too tight. This data feeds back into future proposal calibration.

    Args:
        memory: The agent's persistent memory.
        slo_id: The ID of the breached SLO.
        breach_details: Dict with breach metadata (burn_rate, budget_remaining,
                        slo_created_at, service, operation, etc).
    """
    breaches_store = memory.get("slo_breaches", [])
    if not isinstance(breaches_store, list):
        breaches_store = []

    now = datetime.now(timezone.utc)

    # Determine if this is an "early" breach (within 7 days of creation)
    is_early = False
    created_at_str = breach_details.get("slo_created_at", "")
    if created_at_str:
        try:
            created_at = datetime.fromisoformat(str(created_at_str))
            if (now - created_at) < timedelta(days=7):
                is_early = True
        except (ValueError, TypeError):
            pass

    entry = {
        "slo_id": slo_id,
        "service": breach_details.get("service", ""),
        "operation": breach_details.get("operation", ""),
        "burn_rate": breach_details.get("burn_rate"),
        "budget_remaining": breach_details.get("budget_remaining", 0),
        "is_early_breach": is_early,
        "timestamp": now.isoformat(),
    }

    breaches_store.append(entry)
    # Keep last 500 breaches
    if len(breaches_store) > 500:
        breaches_store = breaches_store[-500:]

    # Use set_sync for in-memory write; caller should persist via save().
    memory.set_sync("slo_breaches", breaches_store)


def get_breach_insights(memory: AgentMemory) -> dict:
    """Get breach pattern insights from memory.

    Analyzes breach history to identify services with too-tight SLOs
    and provides recommendations for target adjustments.
    """
    breaches = memory.get("slo_breaches", [])
    if not isinstance(breaches, list) or not breaches:
        return {
            "total_breaches": 0,
            "early_breaches": 0,
            "services_with_tight_slos": [],
            "recommendation": "No breach data available yet.",
        }

    total = len(breaches)
    early = sum(1 for b in breaches if b.get("is_early_breach", False))

    # Find services with multiple early breaches (tight SLOs)
    early_breach_services: dict[str, int] = {}
    for b in breaches:
        if b.get("is_early_breach", False):
            svc = b.get("service", "unknown")
            early_breach_services[svc] = early_breach_services.get(svc, 0) + 1

    # Services with 2+ early breaches are likely too tight
    tight_services = sorted(
        [svc for svc, count in early_breach_services.items() if count >= 2]
    )

    # Build recommendation
    if early == 0:
        recommendation = (
            f"No early breaches detected across {total} total breaches. "
            f"SLO targets appear well-calibrated."
        )
    elif early / total > 0.3:
        recommendation = (
            f"{early} of {total} breaches occurred within 7 days of SLO "
            f"creation ({early / total * 100:.0f}%). This strongly suggests "
            f"SLO targets are being set too tight. Consider increasing headroom "
            f"by 10-20% for new proposals."
        )
    elif tight_services:
        recommendation = (
            f"{early} early breaches detected. Services with recurring tight "
            f"SLOs: {', '.join(tight_services)}. Consider service-specific "
            f"headroom adjustments for these services."
        )
    else:
        recommendation = (
            f"{early} early breaches detected out of {total} total. "
            f"Monitor for patterns but no immediate adjustment needed."
        )

    return {
        "total_breaches": total,
        "early_breaches": early,
        "services_with_tight_slos": tight_services,
        "recommendation": recommendation,
    }


def summarize_slo_learning(memory: AgentMemory) -> str:
    """Summarize SLO learning for injection into reason() LLM prompt.

    Pulls proposal acceptance stats and breach insights from the SLO
    learning module and returns a concise text block the LLM can use to
    calibrate future proposals.
    """
    try:
        stats = get_proposal_stats(memory)
        breaches = get_breach_insights(memory)
    except Exception:
        return ""

    total_proposals = int(stats.get("total_proposals", 0))
    total_breaches = int(breaches.get("total_breaches", 0))
    if total_proposals == 0 and total_breaches == 0:
        return ""

    parts: list[str] = []
    if total_proposals > 0:
        decided = int(stats.get("decided_proposals", 0))
        acceptance = stats.get("acceptance_rate")
        if decided > 0 and acceptance is not None:
            parts.append(
                f"Past SLO proposals: {total_proposals} total, {decided} decided by a person, "
                f"{float(acceptance):.0%} acceptance rate among those."
            )
        else:
            # Nobody has decided on one: nothing to say about acceptance either way.
            parts.append(f"Past SLO proposals: {total_proposals} total, none decided by a person yet.")
        if stats.get("should_adjust_headroom"):
            adj = float(stats.get("recommended_headroom_adjustment", 0))
            direction = "more" if adj > 0 else "less"
            parts.append(
                f"Recommend {abs(adj) * 100:.0f}% {direction} headroom "
                f"based on outcome patterns."
            )

    if total_breaches > 0:
        recommendation = str(breaches.get("recommendation", ""))
        parts.append(recommendation)

    return " ".join(parts)
