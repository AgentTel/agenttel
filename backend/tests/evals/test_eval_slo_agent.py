"""SLO Agent evaluation tests with real LLM calls and quality grading.

These tests verify that the SLO Agent makes good decisions, not just that the
integration works.  They run against a real LLM provider and grade both structural
correctness (deterministic assertions) and reasoning quality (LLM-as-judge).

Caveat: the LLM-as-judge in ``grading.py`` currently
uses the same provider/model as the agent under test. This biases scores: a green
run prevents prompt-shape regressions but is a weak signal of reasoning quality.
Swap to a stronger, different-family judge before treating scores as a quality claim.

Run:
    pytest tests/evals/test_eval_slo_agent.py -m eval -v

Requires:
    LLM_PROVIDER and LLM_API_KEY environment variables set.
"""

from __future__ import annotations

import pytest

from agenttel_server.agents.slo import SloAgent
from tests.evals.conftest import load_scenarios
from tests.evals.grading import llm_judge

# SDK-attribute scenarios, then plain OpenTelemetry ones (server-computed metrics only).
SCENARIOS = load_scenarios("slo_proposals.yaml") + load_scenarios("slo_proposals_plain_otel.yaml")

_PROPOSAL_SCENARIOS = [s for s in SCENARIOS if s["expected"].get("proposes_slo", True)]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _extract_proposals(actions: list) -> list:
    """Filter actions to only SLO proposals."""
    return [a for a in actions if a.action_type == "propose_slo"]


# ---------------------------------------------------------------------------
# Tests: scenarios where agent SHOULD propose
# ---------------------------------------------------------------------------


@pytest.mark.eval
@pytest.mark.parametrize("scenario", _PROPOSAL_SCENARIOS, ids=lambda s: s["id"])
async def test_slo_proposal_quality(scenario, seed_scenario, setup_storage):
    """Agent should propose SLOs that meet structural and qualitative criteria."""
    await seed_scenario(scenario)
    expected = scenario["expected"]

    agent = SloAgent()
    obs = await agent.observe()
    analysis = await agent.reason(obs)
    actions = await agent.decide(analysis)

    proposals = _extract_proposals(actions)

    # --- Structural grading ---

    min_proposals = expected.get("min_proposals", 1)
    assert len(proposals) >= min_proposals, (
        f"[{scenario['id']}] Expected at least {min_proposals} proposal(s), "
        f"got {len(proposals)}"
    )

    max_proposals = expected.get("max_proposals")
    if max_proposals is not None:
        assert len(proposals) <= max_proposals, (
            f"[{scenario['id']}] Expected at most {max_proposals} proposal(s), "
            f"got {len(proposals)}"
        )

    # Check availability target range if specified
    if "availability_target" in expected:
        bounds = expected["availability_target"]
        # Find the availability proposal
        avail_proposals = [
            p for p in proposals
            if p.params.get("slo_type") == "availability"
        ]
        assert len(avail_proposals) >= 1, (
            f"[{scenario['id']}] Expected an availability proposal"
        )
        target = float(avail_proposals[0].params["target"])
        # Normalise: target may be a fraction (0.999, or 1.0 for 100%) or a percent (99.9)
        target_pct = target * 100 if target <= 1 else target
        assert bounds["min"] <= target_pct <= bounds["max"], (
            f"[{scenario['id']}] Availability target {target_pct}% "
            f"outside [{bounds['min']}, {bounds['max']}]"
        )

    # Check latency target range if specified
    if "latency_target_p99_ms" in expected:
        bounds = expected["latency_target_p99_ms"]
        lat_proposals = [
            p for p in proposals
            if p.params.get("slo_type") == "latency"
        ]
        if lat_proposals:
            target_ms = float(lat_proposals[0].params["target"])
            assert bounds["min"] <= target_ms <= bounds["max"], (
                f"[{scenario['id']}] Latency target {target_ms}ms "
                f"outside [{bounds['min']}, {bounds['max']}]"
            )

    # Check confidence if specified.
    # Two shapes supported:
    #   confidence: { min: 0.5, max: 0.8 }              -- applies to every proposal
    #   confidence:                                      -- per slo_type
    #     availability: { min: 0.7 }
    #     latency:      { max: 0.6 }
    if "confidence" in expected:
        conf = expected["confidence"]
        per_type = any(k in conf for k in ("availability", "latency"))

        def _check_bounds(c: float, b: dict, slo_type: str | None = None) -> None:
            label = f"{slo_type} confidence" if slo_type else "Confidence"
            if "min" in b:
                assert c >= b["min"], (
                    f"[{scenario['id']}] {label} {c} below minimum {b['min']}"
                )
            if "max" in b:
                assert c <= b["max"], (
                    f"[{scenario['id']}] {label} {c} above maximum {b['max']}"
                )

        for p in proposals:
            c = float(p.params.get("confidence", 0))
            if per_type:
                slo_type = p.params.get("slo_type")
                bounds = conf.get(slo_type)
                if bounds:
                    _check_bounds(c, bounds, slo_type)
            else:
                _check_bounds(c, conf)

    # --- Qualitative grading (LLM-as-judge) ---

    qualitative_criteria = scenario.get("grading", {}).get("qualitative", [])
    if qualitative_criteria:
        result = await llm_judge(
            scenario_description=scenario["description"],
            agent_input=scenario["seed"],
            agent_output={
                "analysis": analysis,
                "proposals": [
                    {
                        "action_type": p.action_type,
                        "params": p.params,
                        "description": p.description,
                    }
                    for p in proposals
                ],
            },
            criteria=qualitative_criteria,
        )
        assert result["overall"] >= 0.7, (
            f"[{scenario['id']}] Qualitative score {result['overall']:.2f} "
            f"below 0.7 threshold. Reasoning: {result['reasoning']}"
        )
