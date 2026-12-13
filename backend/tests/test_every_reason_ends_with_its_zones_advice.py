"""Every freeze, lift and warning reason ends with its zone's advice. Green's advice is "safe to deploy", from the green
deploy headline, so a lift into green reads as that headline does:

    checkout's budget is back to 90.0% left (measured over 1.1 of 30 days): safe to deploy.

The other zones keep theirs ("deploy with care", "deploy fixes only", "hold deploys"), and a frozen service's
advice is to hold deploys until its freeze lifts.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents.error_budget import agent as budget_agent_module
from agenttel_server.agents.error_budget.agent import ErrorBudgetAgent
from agenttel_server.agents.error_budget.handlers import (
    DEPLOY_ADVICE,
    reasoning_opening,
    warning_notice,
)
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentConfig, AgentStatus
from agenttel_server.models.slo import SloBudget, SloDefinition, SloType
from tests.sli_traffic import OPERATION, SERVICE

# How much history a budget has, the span, and what follows its figure in a sentence: None is the whole window
SPANS = [
    pytest.param(timedelta(hours=26.4), "1.1 of 30 days", " (measured over 1.1 of 30 days)", id="1.1 of 30 days"),
    pytest.param(timedelta(hours=18.2), "18 hours of 30 days", " (measured over 18 hours of 30 days)", id="18 hours of 30 days"),
    pytest.param(None, None, "", id="the whole window"),
]
ADVICE = {"green": "safe to deploy", "yellow": "deploy with care", "orange": "deploy fixes only", "red": "hold deploys"}


def _no_llm(*_a, **_k):
    raise RuntimeError("no LLM in this test")


@pytest.fixture
def budget_agent(monkeypatch) -> ErrorBudgetAgent:
    """The Error Budget agent on its heuristics, acting by itself."""
    monkeypatch.setattr(budget_agent_module, "get_provider_for_scope", _no_llm)
    agent = ErrorBudgetAgent()
    agent.status, agent.config = AgentStatus.RUNNING, AgentConfig(policy="auto-approve")
    return agent


async def _slo() -> SloDefinition:
    slo = SloDefinition(
        id=str(uuid.uuid4()), name=f"{SERVICE}-availability", service_name=SERVICE,
        operation_name=OPERATION, slo_type=SloType.AVAILABILITY, target=0.999,
    )
    await storage.save_slo(slo)
    return slo


async def _measured(slo: SloDefinition, left: float, burn: float | None, history: timedelta | None) -> None:
    """``slo``'s budget, measured just now over ``history`` (None: the whole window)."""
    now = datetime.now(timezone.utc)
    await storage.save_slo_budget(SloBudget(
        slo_id=slo.id, budget_remaining=left, burn_rate=burn, bad=(1 - left) * 100, total=100_000.0, allowed_bad=100.0,
        computed_at=now, covered_from=now - history if history is not None else None,
    ))


def test_greens_advice_is_safe_to_deploy_as_the_green_deploy_headline_says():
    assert DEPLOY_ADVICE == ADVICE


@pytest.mark.parametrize("zone", ["green", "yellow", "orange", "red"])
@pytest.mark.parametrize(("span", "measured"), [
    ("1.1 of 30 days", " (measured over 1.1 of 30 days)"), (None, ""),
], ids=["1.1 of 30 days", "the whole window"])
def test_every_reasons_budget_ends_with_its_zones_advice(zone, span, measured):
    down = reasoning_opening(SERVICE, 0.9, zone, frozen=False, lifts=False, span=span)
    assert down == f"checkout's budget is down to 90.0% left{measured}: {ADVICE[zone]}."
    if zone != "red":  # a red budget never lifts
        back = reasoning_opening(SERVICE, 0.9, zone, frozen=True, lifts=True, span=span)
        assert back == f"checkout's budget is back to 90.0% left{measured}: {ADVICE[zone]}."
    # A frozen service's advice is to hold deploys, whatever its zone, until its freeze lifts
    held = reasoning_opening(SERVICE, 0.9, zone, frozen=True, lifts=False, span=span)
    assert held == f"checkout's budget is down to 90.0% left{measured}: hold deploys."


def test_a_lift_into_green_reads_as_the_green_deploy_headline():
    assert reasoning_opening(SERVICE, 0.9, "green", frozen=True, lifts=True, span="1.1 of 30 days") == (
        "checkout's budget is back to 90.0% left (measured over 1.1 of 30 days): safe to deploy."
    )


@pytest.mark.parametrize(("history", "_span", "measured"), SPANS)
@pytest.mark.parametrize(("left", "frozen_by", "kind", "opening"), [
    (0.042, None, "enforce_deployment_freeze", "checkout's budget is down to 4.2% left{measured}: hold deploys."),
    (0.9, "error-budget-agent", "lift_deployment_freeze", "checkout's budget is back to 90.0% left{measured}: safe to deploy."),
    (0.40, "error-budget-agent", "lift_deployment_freeze", "checkout's budget is back to 40.0% left{measured}: deploy with care."),
    (0.184, "error-budget-agent", "lift_deployment_freeze", "checkout's budget is back to 18.4% left{measured}: deploy fixes only."),
    (0.40, None, "budget_warning", "checkout's budget is down to 40.0% left{measured}: deploy with care."),
    (0.22, None, "budget_warning", "checkout's budget is down to 22.0% left{measured}: deploy fixes only."),
    (0.40, "sam", "budget_warning", "checkout's budget is down to 40.0% left{measured}: hold deploys."),
], ids=[
    "freeze, red", "lift into green", "lift into yellow", "lift into orange", "warning, yellow", "warning, orange",
    "warning on a freeze a person holds",
])
async def test_every_freeze_lift_and_warning_reason_with_no_llm_ends_its_budget_with_its_zones_advice(
    left, frozen_by, kind, opening, history, _span, measured, budget_agent, memory_telemetry_store, monkeypatch,
):
    await _measured(await _slo(), left, 0.5, history)
    if frozen_by:
        await storage.start_deploy_freeze(SERVICE, reason="r", started_by=frozen_by)
    decided: list = []
    act = budget_agent.act_on_decided

    async def keeping(actions):
        decided.extend(actions)
        return await act(actions)

    monkeypatch.setattr(budget_agent, "act_on_decided", keeping)

    for _ in range(2):
        budget_agent._last_fingerprint_by_tenant.clear()
        await budget_agent.run_cycle()

    reasons = [a.params["reasoning"] for a in decided if a.action_type == kind]
    assert reasons, f"no {kind} decided: {[a.action_type for a in decided]}"
    for reason in reasons:
        assert reason.startswith(f"{opening.format(measured=measured)} Max burn rate: "), reason


@pytest.mark.parametrize(("span", "measured"), [
    ("1.1 of 30 days", " (measured over 1.1 of 30 days)"), (None, ""),
], ids=["1.1 of 30 days", "the whole window"])
def test_a_warning_in_green_ends_its_budget_with_greens_advice(span, measured):
    params = {
        "service": SERVICE, "zone": "green", "budget_remaining": 0.8, "recommendation": "Consider rolling back checkout v1.2.3",
        **({"budget_span": span} if span else {}),
    }

    assert warning_notice(params, frozen=False) == (
        "Budget warning on checkout",
        f"Its budget is down to 80.0% left{measured}: safe to deploy. Consider rolling back checkout v1.2.3.",
    )


DEPLOY_CORRELATION = {
    "is_likely_cause": True, "deploy_service": SERVICE, "deploy_version": "1.2.3", "deployed_at": "2026-11-15T01:00:00+00:00",
    "correlation_confidence": 0.8, "burn_rate_change": 3.5, "burn_rate_before": 0.5, "burn_rate_after": 4.0,
}


@pytest.mark.parametrize(("span", "measured"), [
    ("1.1 of 30 days", " (measured over 1.1 of 30 days)"), (None, ""),
], ids=["1.1 of 30 days", "the whole window"])
@pytest.mark.parametrize("assessed", [False, True], ids=["no assessments", "beside its assessment"])
@pytest.mark.parametrize(("zone", "left", "frozen", "opening"), [
    ("green", 0.8, False, "checkout's budget is down to 80.0% left{measured}: safe to deploy."),
    ("yellow", 0.4, False, "checkout's budget is down to 40.0% left{measured}: deploy with care."),
    ("orange", 0.166, False, "checkout's budget is down to 16.6% left{measured}: deploy fixes only."),
    ("red", 0.042, False, "checkout's budget is down to 4.2% left{measured}: hold deploys."),
    ("green", 0.8, True, "checkout's budget is down to 80.0% left{measured}: hold deploys."),
], ids=["green", "yellow", "orange", "red", "frozen"])
async def test_a_deploys_warning_reason_ends_its_budget_with_its_zones_advice(
    zone, left, frozen, opening, assessed, span, measured, budget_agent, memory_telemetry_store,
):
    """A warning about a deploy opens with its budget and its zone's advice, then what the deploy did to the burn."""
    budget = {"zone": zone, "budget_remaining": left, **({"budget_span": span} if span else {})}
    assessment = {
        "service": SERVICE, "zone": zone, "min_budget_remaining": left, "needs_freeze": False, "can_lift_freeze": False,
        "reasoning": "r", **({"budget_span": span} if span else {}),
    }

    actions = await budget_agent.decide({
        "service_assessments": [assessment] if assessed else [],
        "active_freezes": [SERVICE] if frozen else [],
        "deploy_correlations": [DEPLOY_CORRELATION],
        "service_zones": {SERVICE: budget},
    })

    [warning] = [a for a in actions if a.action_type == "budget_warning" and "deploy_correlation" in a.params]
    assert warning.params["reasoning"] == (
        f"{opening.format(measured=measured)} Deploy correlation: burn rate went from 0.5000 to 4.0000 after deploy"
    )
