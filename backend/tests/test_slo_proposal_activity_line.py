"""A proposal's Activity line: an availability target leaves half its error budget at the baseline, so
its line states no headroom; a latency line keeps its own. Both still store ``headroom_pct``."""

from __future__ import annotations

from agenttel_server.agents.slo.agent import SloAgent

ENTRY = {
    "service": "svc", "operation": "GET /x", "tier": "standard", "error_rate": 0.003, "baseline_error_rate": 0.003,
    "latency_p99_ms": 120.0,
}


def _action(slo_type: str):
    proposals = SloAgent()._heuristic_proposals([ENTRY])
    [index] = [i for i, p in enumerate(proposals) if p["type"] == slo_type]
    [action] = SloAgent()._decide_proposals(proposals, {index})
    return proposals[index], action


def test_an_availability_line_states_no_headroom():
    proposal, action = _action("availability")

    assert action.description == "Propose availability SLO for GET /x on svc: 99.4% availability (baseline: 99.70%)"
    assert action.params["headroom_pct"] == proposal["headroom_pct"]


def test_a_latency_line_keeps_its_headroom():
    proposal, action = _action("latency")

    assert action.description.startswith("Propose latency SLO for GET /x on svc: ")
    assert action.description.endswith(f"(baseline: p99 120 ms, headroom: {proposal['headroom_pct']:g}%)")
