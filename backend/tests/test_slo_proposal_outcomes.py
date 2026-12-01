"""What the SLO agent learns from its proposals is what happened to them.

Running propose_slo saves a proposal for a person to decide on: it's "proposed", not accepted.
Acceptance, and the headroom advice that rests on it, count only a person's decisions ("accepted",
"rejected", "modified"). The summary goes into the model's prompt, so with nobody having decided it
says nothing about acceptance, where it used to say nearly every proposal was accepted.
"""

from __future__ import annotations

from ulid import ULID

from agenttel_server.agents.memory import AgentMemory
from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.agents.slo.learning import get_proposal_stats, summarize_slo_learning
from agenttel_server.models.agent import AgentAction
from agenttel_server.platform.context import get_tenant_id


def _memory(*outcomes: str, slo_type: str = "availability") -> AgentMemory:
    memory = AgentMemory("test-slo-outcomes")
    memory.set_sync("proposal_outcomes", [
        {"slo_type": slo_type, "tier": "standard", "service": "checkout", "operation": f"op {i}", "target": 0.999,
         "headroom_pct": 10, "outcome": outcome, "timestamp": "2026-11-01T00:00:00+00:00"}
        for i, outcome in enumerate(outcomes)
    ])
    return memory


async def test_an_executed_proposal_is_learnt_as_proposed():
    agent = SloAgent()
    action = AgentAction(
        id=str(ULID()), agent_id=agent.id, action_type="propose_slo", description="Propose",
        params={"service": "checkout", "operation": "POST /pay", "slo_type": "availability", "target": 0.999, "headroom_pct": 10},
        status="executed", tenant_id=get_tenant_id(),
    )

    await agent.learn([action])

    [entry] = agent.memory.get("proposal_outcomes")
    assert entry["outcome"] == "proposed"
    assert get_proposal_stats(agent.memory)["acceptance_rate"] is None


def test_proposed_and_none_decided_says_nothing_about_acceptance():
    memory = _memory(*["proposed"] * 10)

    stats = get_proposal_stats(memory)
    summary = summarize_slo_learning(memory)

    assert (stats["total_proposals"], stats["decided_proposals"], stats["acceptance_rate"]) == (10, 0, None)
    assert not stats["should_adjust_headroom"]
    assert summary == "Past SLO proposals: 10 total, none decided by a person yet."
    assert "accept" not in summary and "%" not in summary and "headroom" not in summary


def test_entries_saved_as_approved_are_read_as_proposed():
    # learn() wrote "approved" for every proposal it saved; no person's decision was ever written so.
    memory = _memory(*["approved"] * 12)

    stats = get_proposal_stats(memory)
    summary = summarize_slo_learning(memory)

    assert (stats["total_proposals"], stats["decided_proposals"], stats["acceptance_rate"]) == (12, 0, None)
    assert stats["by_type"] == {"availability": {"total": 12, "decided": 0, "accepted": 0}}
    # Before: "100% acceptance rate" and advice to tighten headroom, from no decision at all.
    assert not stats["should_adjust_headroom"]
    assert "100%" not in summary and "Recommend" not in summary


def test_rates_and_advice_are_over_a_persons_decisions_only():
    # 5 decided among 25: 3 rejected is a rejection rate of 60%, over the 40% that asks for more headroom.
    memory = _memory(*["proposed"] * 17, *["approved"] * 3, "rejected", "rejected", "rejected", "accepted", "modified")

    stats = get_proposal_stats(memory)

    assert (stats["total_proposals"], stats["decided_proposals"]) == (25, 5)
    assert stats["acceptance_rate"] == 0.2
    assert (stats["should_adjust_headroom"], stats["recommended_headroom_adjustment"]) == (True, 0.1)
    assert stats["by_type"]["availability"] == {"total": 25, "decided": 5, "accepted": 1}
    assert summarize_slo_learning(memory) == (
        "Past SLO proposals: 25 total, 5 decided by a person, 20% acceptance rate among those. "
        "Recommend 10% more headroom based on outcome patterns."
    )


def test_the_thresholds_count_decisions_not_proposals():
    few = get_proposal_stats(_memory(*["proposed"] * 100, "rejected", "rejected", "rejected", "rejected"))
    assert few["decided_proposals"] == 4 and not few["should_adjust_headroom"]  # under 5 decisions: no advice

    tighter = get_proposal_stats(_memory(*["proposed"] * 50, *["accepted"] * 10))
    assert tighter["acceptance_rate"] == 1.0
    assert (tighter["should_adjust_headroom"], tighter["recommended_headroom_adjustment"]) == (True, -0.03)
