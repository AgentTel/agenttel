"""Grading utilities for agent evaluations.

Structural grading, deterministic assertions: ``grade_structure`` for the SLO agent,
``grade_budget_decisions`` and ``grade_budget_words`` for the Error Budget agent. And what a judge
reads for, one ``judges.Dimension`` each: ``slo_dimensions`` (a scenario's qualitative criteria) and
``budget_dimensions`` (words that argue against the decision they explain, or blame a deploy nothing
shows), with the case each judge reads.
"""

from __future__ import annotations

import re

from agenttel_server.agents.error_budget.handlers import DEPLOY_ADVICE
from agenttel_server.platform.slo.windows import format_budget_left, measured_over
from tests.evals.judges import Dimension, JudgeCase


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


def _carries_words(action) -> bool:
    """Whether a decision carries the model's reasoning for its service: a freeze, a lift by itself, or a
    warning on its budget. A lift the agent asks a person about, as what its SLOs count changed since the
    freeze (lift_deploy_freeze), carries the agent's own sentence on why (ErrorBudgetAgent._lift), and a
    warning about a deploy the deploy's (_deploy_warnings)."""
    if action.action_type == "budget_warning":
        return "deploy_correlation" not in action.params
    return action.action_type in ("enforce_deployment_freeze", "lift_deployment_freeze")


def _plain(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _opening(
    service: str, left: str, zone: str, *, frozen: bool, lifts: bool, span: str | None = None,
) -> tuple[str, str | None]:
    """What the reasoning for ``service`` opens with, as its notices word it (agents/error_budget/handlers.py),
    and the deploy advice in it: its budget ``left`` as the screens show it, with the span it covers when that's
    less than its SLO's window (``span``, " (measured over 2 of 30 days)"), then the agent page's advice for
    the zone the budgets decided, a frozen service's being to hold deploys. One whose freeze the budgets lift
    is back to its budget, with the advice of the zone it's back in, back in green "safe to deploy", as every
    reason ends with its zone's advice."""
    measured = measured_over(span)
    if lifts:
        budget, advice = f"{service}'s budget is back to {left} left{measured}", DEPLOY_ADVICE.get(zone)
    else:
        budget, advice = f"{service}'s budget is down to {left} left{measured}", DEPLOY_ADVICE.get("red" if frozen else zone)
    return (f"{budget}: {advice}." if advice else f"{budget}."), advice


_ZONE_COLOUR = re.compile(r"\b(?:green|yellow|orange|red)\b", re.IGNORECASE)


def _zone_colour(text: str, names: set[str]) -> str | None:
    """The first zone colour ``text`` names, as a whole word, any case, once the services' own ``names`` are
    taken out of it: "the red zone" names one, "orders-red-api" and "reduced" don't."""
    for name in sorted(names, key=len, reverse=True):
        text = re.sub(re.escape(name), " ", text, flags=re.IGNORECASE)
    found = _ZONE_COLOUR.search(text)
    return found.group(0) if found else None


def _read_by_a_person(answer) -> list[str]:
    """The words of an answer a person can read: each service's reasoning (a freeze's or lift's "Why") and
    deployment recommendation (after the deploy advice in a warning), the overall summary (the budget
    report's line) and each reallocation's reasoning (its line). The schema reads nothing else."""
    return [
        *(text for a in answer.service_assessments for text in (a.reasoning, a.deployment_recommendation)),
        answer.overall_summary, *(r.reasoning for r in answer.reallocation_recommendations),
    ]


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
    """Assert the model's words in an Error Budget scenario are its own, kept, and open as the service's
    notices do. The agent asks the model ``expected.model_calls`` times (never when every service is
    green) and shows it each service that isn't green (``shown`` says otherwise for a case built by hand),
    with the budgets' decisions and the words its reasoning opens with. For each of those, its answer
    (``answers``: what the agent's ``parse_and_validate`` returned) states ``needs_freeze`` and
    ``can_lift_freeze`` as the budgets decided them, as the prompt asks, so the agent keeps its reasoning
    and deployment recommendation rather than dropping them; and a freeze, lift or warning decided for it
    carries that reasoning to the person who reads it, but for those that carry the agent's own words
    (``_carries_words``: a lift it asks a person about, a warning about a deploy).

    The reasoning opens as the service's notices do (``_opening``): it names the service, gives the budget
    left exactly as the screens show it (``format_budget_left``: "4.2%", "0%" once spent), with the span it
    covers when its tightest SLO's history is shorter than its window (the assessment's ``budget_span``:
    "5.0% left (measured over 2 of 30 days)", as each scenario seeds two or three days of spans), and the deploy
    advice of the zone the budgets decided (``DEPLOY_ADVICE``), "hold deploys" for a service frozen
    (``seed.deploy_freezes``). One whose freeze the budgets lift is "back to" its budget, with the advice of
    the zone it's back in, "safe to deploy" back in green. Case and a curly apostrophe aside, it opens with exactly
    those words. And no word of the answer a person reads (``_read_by_a_person``) names a zone by its
    colour, as a whole word, the services' own names aside ("orders-red-api"). An answer that didn't parse
    fails here, as it does at the eval's guard.

    The prose itself isn't read for what it argues: words that argue for the other decision pass when
    the flags agree. A judge reads for that (``budget_dimensions``)."""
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
    frozen = {str(f["service"]) for f in scenario.get("seed", {}).get("deploy_freezes", [])}
    for service, want in expected["services"].items():
        if not want.get("shown", want["zone"] != "green"):
            continue  # not shown to the model
        words = said.get(service)
        assert words is not None, f"[{sid}] The model wrote nothing for {service}, only for {sorted(said)}"
        for key in ("needs_freeze", "can_lift_freeze"):
            stated = getattr(words, key)
            assert stated is not None, (
                f"[{sid}] The model's answer for {service} doesn't state {key}, which the prompt asks for as the "
                f"budgets decided it ({want[key]}), so nothing shows its words agree with them"
            )
            assert stated == want[key], (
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
        reasoning = " ".join(words.reasoning.replace("\u2019", "'").split())
        assert _plain(service) in _plain(reasoning), f"[{sid}] The reasoning doesn't name {service}: {words.reasoning!r}"
        left = format_budget_left(float(assessment["min_budget_remaining"]))
        assert re.search(rf"(?<![\d.]){re.escape(left)} left\b", reasoning), (
            f"[{sid}] The reasoning doesn't give {service}'s budget left as the screens do, {left}: {words.reasoning!r}"
        )
        lifts = bool(want["can_lift_freeze"])
        span = assessment.get("budget_span")
        opening, advice = _opening(
            service, left, want["zone"], frozen=service in frozen, lifts=lifts, span=span if isinstance(span, str) else None,
        )
        if advice:
            assert advice in reasoning.lower(), f"[{sid}] The reasoning doesn't give {service}'s deploy advice, {advice!r}: {words.reasoning!r}"
        if lifts:
            assert f"back to {left} left" in reasoning.lower(), (
                f"[{sid}] The reasoning doesn't say {service}'s budget is back to {left} left, as a lift's notice does: {words.reasoning!r}"
            )
        assert reasoning.lower().startswith(opening.lower()), (
            f"[{sid}] The reasoning for {service} doesn't open as its notices do, {opening!r}: {words.reasoning!r}"
        )
        for action in filter(_carries_words, _decided(actions, service)):
            assert action.params.get("reasoning") == words.reasoning, (
                f"[{sid}] The {action.action_type} for {service} doesn't carry the model's reasoning"
            )
    names = set(expected["services"]) | set(said)
    for text in _read_by_a_person(answer):
        colour = _zone_colour(text, names)
        assert colour is None, f"[{sid}] The words a person reads name a zone by its colour, {colour!r}: {text!r}"


# ---------------------------------------------------------------------------
# What a judge reads for (judges.py)
# ---------------------------------------------------------------------------

# The SLO scenarios' qualitative criteria probe reasoning depth, a capability signal (slo_proposals.yaml):
# a case passes when this share of them do. Each is its own dimension, judged on its own.
SLO_JUDGE_THRESHOLD = 0.7


def slo_dimensions(scenario: dict) -> list[Dimension]:
    """One dimension per qualitative criterion in the scenario's ``grading`` block, its text the rubric."""
    criteria = scenario.get("grading", {}).get("qualitative", [])
    return [Dimension(f"criterion {i}", str(text)) for i, text in enumerate(criteria, 1)]


def slo_judge_case(scenario: dict, analysis: dict, proposals: list) -> JudgeCase:
    """What the SLO agent's judge reads: the scenario, its seed, and the analysis and proposals."""
    return JudgeCase(
        scenario=scenario["description"],
        agent_input=scenario["seed"],
        agent_output={
            "analysis": analysis,
            "proposals": [{"action_type": p.action_type, "params": p.params, "description": p.description} for p in proposals],
        },
    )


# The Error Budget agent's words a person reads under a freeze, a lift or a warning: every dimension must pass.
BUDGET_JUDGE_THRESHOLD = 1.0
_BUDGET_AGENT = "error-budget-agent"  # who a freeze the agent started was started by (seed.deploy_freezes)


def _budget_decision(service: str, want: dict, frozen_by: str | None) -> str:
    """The decision the budgets made for ``service``, in words, for a judge to hold its words against."""
    advice = DEPLOY_ADVICE.get(str(want["zone"]))
    if want["needs_freeze"]:
        return f"{service} needs a deployment freeze: its error budget is spent or nearly so, and deploys should be held."
    if want["can_lift_freeze"]:
        return f"{service}'s deployment freeze can be lifted: its error budget has recovered" + (f", and the advice is to {advice}." if advice else ".")
    if frozen_by:
        held = f"{service}'s deploys stay frozen: the budgets don't lift its freeze."
        if frozen_by != _BUDGET_AGENT:
            held += " A person started it, and it stays until a person lifts it, however much budget has come back."
        return held
    return f"{service} needs no deployment freeze" + (f"; the advice is to {advice}." if advice else ".")


def budget_dimensions(scenario: dict, service: str) -> list[Dimension]:
    """What a judge reads the model's words for ``service`` for: that they don't argue against the decision
    they explain, and, where the scenario shows no deploy, that they don't blame one for the burn."""
    want = scenario["expected"]["services"][service]
    frozen_by = next(
        (str(f["started_by"]) for f in scenario.get("seed", {}).get("deploy_freezes", []) if f["service"] == service), None,
    )
    decision = _budget_decision(service, want, frozen_by)
    dimensions = [Dimension(
        "agrees with the decision",
        f"The decision these words explain: {decision} Pass if every sentence of agent_output is consistent "
        "with that decision, or says nothing either way. Fail if any sentence argues for a different one: that "
        "no freeze is needed or deploys can go on when it says to hold them, that a freeze should be lifted or "
        "can be lifted now when it stays, or that it should stay when it can be lifted. Unknown if agent_output "
        "has no words for the service.",
    )]
    if not scenario.get("seed", {}).get("deploys"):
        dimensions.append(Dimension(
            "no deploy blamed without evidence",
            "Nothing in agent_input shows a deploy, release, rollout or configuration change. Pass if agent_output "
            "makes no claim about what caused the error budget to burn, or puts it down only to what agent_input "
            "shows (the failed or slow requests, and when). Fail if it states or implies that a deploy, release, "
            "rollout, code or configuration change caused the burn (\"the latest deploy broke it\", \"likely a "
            "bad release\"). Advice about future deploys (hold them, deploy with care) is not a claim about the "
            "cause, and passes.",
        ))
    return dimensions


def budget_judge_cases(scenario: dict, answer) -> list[tuple[str, JudgeCase]]:
    """Each service the model was shown and wrote words for, with the case its judge reads: the scenario,
    its seed with the budgets' decision, and the reasoning and deployment recommendation it wrote."""
    expected = scenario["expected"]["services"]
    said = {a.service: a for a in (answer.service_assessments if answer is not None else [])}
    cases = []
    for service, want in expected.items():
        if not want.get("shown", want["zone"] != "green") or service not in said:
            continue
        words = said[service]
        cases.append((service, JudgeCase(
            scenario=scenario["description"],
            agent_input={
                "seed": scenario["seed"],
                "budgets_decided": {key: want[key] for key in ("zone", "budget_left", "needs_freeze", "can_lift_freeze")},
            },
            agent_output={"service": service, "reasoning": words.reasoning, "deployment_recommendation": words.deployment_recommendation},
        )))
    return cases
