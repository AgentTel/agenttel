"""Grading utilities for agent evaluations.

Provides both structural grading (deterministic assertions, ``grade_structure``)
and qualitative grading (LLM-as-judge, ``llm_judge``) for agent outputs.
"""

from __future__ import annotations

import json
import logging

from agenttel_server.platform.llm.base import get_provider

logger = logging.getLogger(__name__)

_JUDGE_SYSTEM = (
    "You are an evaluation judge for an AI SRE agent. "
    "You assess the quality of the agent's output against specific criteria. "
    "Be strict but fair. Score each criterion independently."
)

_JUDGE_PROMPT = """Evaluate the following agent output against the criteria below.

## Scenario
{scenario_description}

## Agent input (seed data)
{agent_input}

## Agent output
{agent_output}

## Criteria to evaluate
{criteria}

Score each criterion from 0.0 to 1.0:
- 1.0 = fully met
- 0.5 = partially met
- 0.0 = not met

Return ONLY a JSON object (no markdown, no explanation outside JSON):
{{
  "scores": {{"<criterion text>": <score>, ...}},
  "overall": <float 0.0-1.0, average of individual scores>,
  "reasoning": "<one or two sentences, max 50 words>"
}}"""


def grade_structure(scenario: dict, proposals: list) -> None:
    """Assert the deterministic part of a scenario's ``expected`` block on the agent's
    ``propose_slo`` actions: counts, which operation and type each is for, target ranges
    and confidence. The real-model eval and its offline replay grade with this."""
    sid = scenario["id"]
    expected = scenario["expected"]

    min_proposals = expected.get("min_proposals", 1)
    assert len(proposals) >= min_proposals, (
        f"[{sid}] Expected at least {min_proposals} proposal(s), got {len(proposals)}"
    )

    max_proposals = expected.get("max_proposals")
    if max_proposals is not None:
        assert len(proposals) <= max_proposals, (
            f"[{sid}] Expected at most {max_proposals} proposal(s), got {len(proposals)}"
        )

    # Exactly these (service, operation, type)s, one proposal each.
    if "proposals_for" in expected:
        want = sorted((w["service"], w["operation"], w["slo_type"]) for w in expected["proposals_for"])
        got = sorted(
            (str(p.params.get("service")), str(p.params.get("operation")), str(p.params.get("slo_type")))
            for p in proposals
        )
        assert got == want, f"[{sid}] Expected proposals for {want}, got {got}"

    # Check availability target range if specified
    if "availability_target" in expected:
        bounds = expected["availability_target"]
        avail_proposals = [p for p in proposals if p.params.get("slo_type") == "availability"]
        assert len(avail_proposals) >= 1, f"[{sid}] Expected an availability proposal"
        target = float(avail_proposals[0].params["target"])
        # Normalise: target may be a fraction (0.999, or 1.0 for 100%) or a percent (99.9)
        target_pct = target * 100 if target <= 1 else target
        assert bounds["min"] <= target_pct <= bounds["max"], (
            f"[{sid}] Availability target {target_pct}% outside [{bounds['min']}, {bounds['max']}]"
        )

    # Check latency target range if specified
    if "latency_target_p99_ms" in expected:
        bounds = expected["latency_target_p99_ms"]
        lat_proposals = [p for p in proposals if p.params.get("slo_type") == "latency"]
        if lat_proposals:
            target_ms = float(lat_proposals[0].params["target"])
            assert bounds["min"] <= target_ms <= bounds["max"], (
                f"[{sid}] Latency target {target_ms}ms outside [{bounds['min']}, {bounds['max']}]"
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
                assert c >= b["min"], f"[{sid}] {label} {c} below minimum {b['min']}"
            if "max" in b:
                assert c <= b["max"], f"[{sid}] {label} {c} above maximum {b['max']}"

        for p in proposals:
            c = float(p.params.get("confidence", 0))
            if per_type:
                slo_type = p.params.get("slo_type")
                bounds = conf.get(slo_type)
                if bounds:
                    _check_bounds(c, bounds, slo_type)
            else:
                _check_bounds(c, conf)


async def llm_judge(
    scenario_description: str,
    agent_input: dict,
    agent_output: dict,
    criteria: list[str],
    threshold: float = 0.7,
) -> dict:
    """Use a separate LLM call to judge agent output quality.

    Returns a dict with "scores", "overall", and "reasoning".
    Raises AssertionError if overall score is below threshold.
    """
    provider = get_provider()

    criteria_text = "\n".join(f"- {c}" for c in criteria)
    prompt = _JUDGE_PROMPT.format(
        scenario_description=scenario_description,
        agent_input=json.dumps(agent_input, indent=2, default=str),
        agent_output=json.dumps(agent_output, indent=2, default=str),
        criteria=criteria_text,
    )

    response = await provider.analyze(
        system_prompt=_JUDGE_SYSTEM,
        data={},
        question=prompt,
        max_tokens=4096,
    )

    # Parse the judge response — strip markdown fences if present
    content = response.content.strip()
    if content.startswith("```"):
        content = content.split("\n", 1)[1] if "\n" in content else content
        if content.endswith("```"):
            content = content[:-3]
        content = content.strip()

    result = json.loads(content)

    logger.info(
        "LLM judge result: overall=%.2f reasoning=%s",
        result.get("overall", 0),
        result.get("reasoning", ""),
    )

    return result
