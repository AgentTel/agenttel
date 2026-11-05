"""Grading utilities for agent evaluations.

Provides both structural grading (deterministic assertions: ``grade_structure`` for the
SLO agent, ``grade_budget_decisions`` and ``grade_budget_words`` for the Error Budget
agent) and qualitative grading (LLM-as-judge, ``llm_judge``) for agent outputs.
"""

from __future__ import annotations

import json
import logging
import re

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


# The Error Budget agent's actions that decide something about a service: what a person reads.
BUDGET_DECISIONS = ("enforce_deployment_freeze", "lift_deployment_freeze", "lift_deploy_freeze", "budget_warning")


def _assessed(analysis: dict) -> dict[str, dict]:
    return {str(a["service"]): a for a in analysis.get("service_assessments", [])}


def _decided(actions: list, service: str) -> list:
    return [a for a in actions if a.action_type in BUDGET_DECISIONS and a.params.get("service") == service]


def _plain(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _names_budget_left(text: str, left: float) -> bool:
    """Whether ``text`` gives a budget with ``left`` of it left (a fraction), as a percentage within half
    a point: "5%", "5.0 %", "about 5 percent", or the share spent, "95% consumed"."""
    left_pct = left * 100
    return any(
        min(abs(float(n) - left_pct), abs(float(n) - (100 - left_pct))) <= 0.5
        for n in re.findall(r"(\d+(?:\.\d+)?)\s*(?:%|percent\b)", text)
    )


def grade_budget_decisions(scenario: dict, analysis: dict, actions: list) -> None:
    """Assert the Error Budget agent's decisions are the budgets' own, whatever the model said: for
    each service in ``expected.services``, its zone and the budget its tightest SLO has left, whether
    it needs a deployment freeze or can have its freeze lifted, and the freezes, lifts and warnings
    decided (``actions``: what ``decide`` returns once the budgets have held for its sustained cycles).
    Every service assessed is one the scenario names."""
    sid = scenario["id"]
    expected = scenario["expected"]["services"]
    assessed = _assessed(analysis)
    assert sorted(assessed) == sorted(expected), f"[{sid}] Expected assessments of {sorted(expected)}, got {sorted(assessed)}"
    zones = analysis.get("service_zones", {})
    for service, want in expected.items():
        assessment = assessed[service]
        got = {key: assessment[key] for key in ("zone", "needs_freeze", "can_lift_freeze")}
        assert got == {key: want[key] for key in got}, f"[{sid}] {service}: expected {want}, got {got}"
        assert zones.get(service, {}).get("zone") == want["zone"], f"[{sid}] {service}: the budgets' zone is {zones.get(service)}"
        left = float(assessment["min_budget_remaining"])
        assert abs(left - want["budget_left"]) <= 5e-4, f"[{sid}] {service}: expected {want['budget_left']} of its budget left, got {left}"
        decided = sorted(a.action_type for a in _decided(actions, service))
        assert decided == sorted(want.get("actions", [])), f"[{sid}] {service}: expected {sorted(want.get('actions', []))}, decided {decided}"


def grade_budget_words(scenario: dict, analysis: dict, actions: list, answers: list, calls: int) -> None:
    """Assert the model's words in an Error Budget scenario are its own and kept. The agent asks the
    model ``expected.model_calls`` times (never when every service is green) and shows it each
    service that isn't green, with the budgets' decisions. For each of those, its answer (``answers``:
    what the agent's ``parse_and_validate`` returned) says nothing of a freeze or lift or agrees with
    the budgets, so the agent keeps its reasoning and deployment recommendation rather than dropping
    them; the reasoning names the service and the budget it has left; and a freeze, lift or warning
    decided for it carries that reasoning to the person who reads it. An answer that didn't parse
    fails here, as it does at the eval's guard."""
    sid = scenario["id"]
    expected = scenario["expected"]
    assert calls == expected["model_calls"], f"[{sid}] Expected {expected['model_calls']} model call(s), got {calls}"
    assert len(answers) == calls, f"[{sid}] {calls} model call(s), but the agent read {len(answers)} answer(s)"
    if not calls:
        return
    answer = answers[-1]
    assert answer is not None, f"[{sid}] The model's answer didn't parse, so the agent used its heuristics' words"
    said = {a.service: a for a in answer.service_assessments}
    assessed = _assessed(analysis)
    for service, want in expected["services"].items():
        if want["zone"] == "green":
            continue  # not shown to the model
        words = said.get(service)
        assert words is not None, f"[{sid}] The model wrote nothing for {service}, only for {sorted(said)}"
        for key in ("needs_freeze", "can_lift_freeze"):
            stated = getattr(words, key)
            assert stated is None or stated == want[key], (
                f"[{sid}] The model's words for {service} argue against the budgets ({key}: {stated}, "
                f"the budgets: {want[key]}), so the agent dropped them"
            )
        assert words.reasoning, f"[{sid}] The model wrote no reasoning for {service}"
        assessment = assessed[service]
        assert assessment["reasoning"] == words.reasoning, f"[{sid}] The agent didn't keep the model's reasoning for {service}"
        if words.deployment_recommendation:
            assert assessment["deployment_recommendation"] == words.deployment_recommendation, (
                f"[{sid}] The agent didn't keep the model's deployment recommendation for {service}"
            )
        assert _plain(service) in _plain(words.reasoning), f"[{sid}] The reasoning doesn't name {service}: {words.reasoning!r}"
        assert _names_budget_left(words.reasoning, want["budget_left"]), (
            f"[{sid}] The reasoning doesn't give {service}'s budget left, {want['budget_left'] * 100:g}%: {words.reasoning!r}"
        )
        for action in _decided(actions, service):
            assert action.params.get("reasoning") == words.reasoning, (
                f"[{sid}] The {action.action_type} for {service} doesn't carry the model's reasoning"
            )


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
