"""Every availability target the SLO agent gives an operation whose target rests on a sample is on
its usual steps, and none is above what that sample supports. The agent's own from a baseline is on them too.

The steps are ``heuristic_availability_target``'s: over 99%, 4 places (99.61%), under the tier's
ceiling for a proposal; at or under 99%, a 0.5-point step (97.5%, 98%, 98.5%), never under 90%. With
no baseline error rate the target rests on the operation's sample, and one function rounds it down
onto them, ``snap_availability_target``:

    the heuristics ──▶ a new card, and the hourly or daily re-check of a pending one
    cap_to_sample  ──▶ an LLM's target over what the sample supports, lowered
    sample_fields  ──▶ the highest target the sample supports and the tier allows, as the LLM is given it

An LLM's own target stands where its words are true (``sample.stands_on_the_steps``): on the steps
at or under the cap and the tier's ceiling, kept as it wrote it; or over a cap that is the most the
sample supports to 0.01 points and under the ceiling, lowered to it, "the most that … support". Any
other gives way to the heuristics' proposal: 98.71% under a cap of 99.88%, 99% over 1,600 failed of
100,000 requests, which support 98.26%, where the step under that, 98%, isn't the most, or 99.9% on
a background-tier sample that supports 99.54%, over the tier's 99%, where the ceiling holds the target.

A proposal's target from a baseline doesn't rest on a sample: the heuristics' leaves half the budget
at its error rate, rounded down onto the same steps, as one from a sample does at the sample's bound.
A recommendation's or a warning's suggested target from a shifted baseline allows 3 times the week's
average error rate, rounded down onto the same steps, between 90% and 99.99%: an average of 0.40% or
0.43% suggests 98.5%, never 98.8% or 98.71%.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone

import pytest
from ulid import ULID

from agenttel_server.agents.slo import agent as slo_agent_module
from agenttel_server.agents.slo.agent import SloAgent, _can_propose, _target_for_baseline
from agenttel_server.agents.slo.benchmarks import (
    AVAILABILITY_FLOOR,
    get_benchmark_for_tier,
    heuristic_availability_target,
    on_the_steps,
    snap_availability_target,
)
from agenttel_server.agents.slo.sample import cap_to_sample, error_rate_upper_bound, sample_fields
from agenttel_server.data.storage import storage
from agenttel_server.models.slo import SloProposal, SloType
from agenttel_server.platform.llm.base import LLMResponse
from tests.sli_traffic import OPERATION, SERVICE, seed_operation, write_traffic

TIERS = ("critical", "standard", "background")
REQUESTS = (60, 88, 182, 500, 700, 901, 1_000, 2_000, 4_000, 5_337, 10_000, 20_000, 72_000)
FAILED_SHARES = (0.0, 0.0005, 0.0015, 0.003, 0.005, 0.0075, 0.0096, 0.0125, 0.016, 0.025, 0.04, 0.06, 0.09)
LLM_TARGETS = (0.85, 0.9, 0.95, 0.97, 0.97123, 0.98, 0.9849, 0.985, 0.9871, 0.99, 0.99355, 0.995, 0.999, 0.9995, 0.9999, 1.0)
FROM_THE_LLM = "From the LLM."


def _on_the_grid(target: float) -> bool:
    """Over 99%, a whole number of 0.01 points; at or under it, of 0.5 points."""
    units = round(target * 10_000)
    if abs(target * 10_000 - units) > 1e-6:
        return False
    return units > 9_900 or units % 50 == 0


def _on_steps(target: float) -> bool:
    """On the grid, and at least the 90% an SLO accepts."""
    return _on_the_grid(target) and target >= AVAILABILITY_FLOOR


def _as_the_card_shows_it(target: float) -> float:
    """``SloAgent._with_evidence``: an availability target to 4 places, under 100%."""
    return min(round(target, 4), 0.9999)


def _the_most(failed: float, requests: float) -> float:
    """1 - U to 0.01 points, rounded down: the most the sample supports, as a card can say it."""
    return math.floor(round((1.0 - error_rate_upper_bound(failed, requests)) * 10_000, 6)) / 10_000


def _operation(requests: float, failed: float, *, tier: str = "standard", name: str = "GET /products") -> dict:
    """One operation as observe() reports it: the aggregator window's span count and error rate."""
    return {
        "service": "storefront", "operation": name, "tier": tier,
        "error_rate": failed / requests, "latency_p99_ms": 120.0, "throughput_rpm": 156.0,
        "computed_span_count": float(requests),
    }


def _llm_availability(target: float, operation: str = "GET /products") -> dict:
    return {
        "service": "storefront", "operation": operation, "type": "availability", "target": target,
        "baseline": 1.0, "headroom_pct": 0.1, "reasoning": FROM_THE_LLM, "confidence": 0.5,
    }


class _LLM:
    """Answers with fixed proposals and keeps the data it was sent."""

    def __init__(self, *proposals: dict) -> None:
        self._content = json.dumps({"proposals": list(proposals)})
        self.sent: dict | None = None

    async def analyze(self, system_prompt, data, question, max_tokens=2048):
        self.sent = data
        return LLMResponse(content=self._content, model="fake", usage={})


@pytest.fixture
def heuristics_only(monkeypatch):
    def no_llm(*args, **kwargs):
        raise RuntimeError("no LLM in this test")

    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", no_llm)


def _answering(monkeypatch, *proposals: dict) -> _LLM:
    llm = _LLM(*proposals)
    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda *a, **k: llm)
    return llm


async def _proposals(*entries: dict) -> list[dict]:
    return (await SloAgent().reason({"services": list(entries), "budgets": []}))["proposals"]


def _availability(proposals: list[dict]) -> list[dict]:
    return [p for p in proposals if p["type"] == "availability"]


# --- the snap ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(("value", "snapped"), [
    (0.98711, 0.985),  # what 96 failed of 10,000 support: 98.5%, never 98.71%
    (0.9899, 0.985),
    (0.99, 0.99),
    (0.990004, 0.99),
    (0.99357, 0.9935),
    (0.996481, 0.9964),  # rounded down, not to the nearest
    (0.975, 0.975),
    (0.97499999999, 0.975),  # float noise isn't a step down
    (0.97977, 0.975),
    (0.99999, 0.9999),
    (1.0, 0.9999),
])
def test_a_value_snaps_down_onto_the_steps(value, snapped):
    assert snap_availability_target(value) == snapped


def test_the_snap_holds_to_a_ceiling():
    assert snap_availability_target(0.99995, get_benchmark_for_tier("standard")["availability_target"]) == 0.999
    assert snap_availability_target(0.995, get_benchmark_for_tier("background")["availability_target"]) == 0.99


# --- every path, over a grid -------------------------------------------------------------------------


def _grid():
    for tier in TIERS:
        for requests in REQUESTS:
            for share in FAILED_SHARES:
                yield tier, requests, round(requests * share)


def test_no_target_the_agent_gives_is_off_the_steps_or_over_what_the_sample_supports():
    """Over (requests, failures, tier, LLM target): the heuristics' targets (a new card's, and a
    re-check's, which reuses them), the highest target the LLM is given, and what an LLM's target
    becomes on its way to a card (``SloAgent._on_the_steps``, then ``cap_to_sample``) are on the steps,
    at most 1 - U and at most the tier's ceiling. An LLM's target is kept only on the steps, and
    lowered only to the most the sample supports where that is under the tier's ceiling, so "the most
    that … support" is true and the sample is what holds it; any other is the heuristics' proposal, in
    their words, among them every LLM target over a ceiling that is at or under what the sample
    supports."""
    agent = SloAgent()
    on_cards: list[float] = []
    kept = lowered = instead = over_the_ceiling = 0
    for tier, requests, failed in _grid():
        entry = _operation(requests, failed, tier=tier)
        supported = 1.0 - error_rate_upper_bound(failed, requests)
        by_the_sample = snap_availability_target(supported)
        ceiling = get_benchmark_for_tier(tier)["availability_target"]
        where = f"{failed} failed of {requests:,}, {tier}"

        for proposal in _availability(agent._heuristic_proposals([entry])):
            target = proposal["target"]
            on_cards.append(target)
            assert _on_steps(target), f"{where}: heuristics {target}"
            assert target <= supported, f"{where}: heuristics {target} over 1 - U {supported}"
            assert target <= ceiling, where
            assert "Lowered from" not in proposal["reasoning"], where

        # Under 90% only where the LLM isn't asked: such a sample doesn't decide (sample_decides).
        given = sample_fields(entry)["sample"]["max_availability"]
        assert _on_the_grid(given), f"{where}: max_availability {given}"
        assert given == min(by_the_sample, ceiling), where

        if not _can_propose(entry, SloType.AVAILABILITY):
            continue  # the LLM isn't asked for this one's availability
        entries = {("storefront", "GET /products"): {**entry, "missing_types": ["availability"]}}
        for llm_target in LLM_TARGETS:
            [proposal] = cap_to_sample(
                agent._on_the_steps([_llm_availability(llm_target)], list(entries.values())), entries,
            )
            target = _as_the_card_shows_it(proposal["target"])
            on_cards.append(target)
            what = f"{where}: LLM {llm_target} -> {target}"
            assert _on_steps(target), what
            assert target <= supported, f"{what} over 1 - U {supported}"
            assert target <= ceiling, f"{what} over the tier's ceiling {ceiling}"
            held_by_the_ceiling = llm_target > ceiling and ceiling <= by_the_sample
            if not proposal["reasoning"].startswith(FROM_THE_LLM):
                instead += 1
                over_the_ceiling += held_by_the_ceiling
                assert proposal["reasoning"].startswith(f"Availability SLO based on {failed:,} failed of {requests:,}"), what
                assert "Lowered from" not in proposal["reasoning"], what
            elif "Lowered from" in proposal["reasoning"]:
                lowered += 1
                assert not held_by_the_ceiling, f"{what}: the ceiling holds it, not the sample"
                assert proposal["target"] == _the_most(failed, requests) < ceiling, what
            else:
                kept += 1
                assert not held_by_the_ceiling, what
                assert proposal["reasoning"] == FROM_THE_LLM and proposal["target"] == llm_target, what

    assert kept > 100 and lowered > 100 and instead > 100  # every way, at or under 99% too
    assert over_the_ceiling > 50  # given way where the ceiling, not the sample, holds the target
    assert any(t <= 0.99 for t in on_cards) and any(t > 0.99 for t in on_cards)
    assert 0.9871 not in on_cards


# --- a target from a baseline ------------------------------------------------------------------------


@pytest.mark.parametrize(("baseline", "tier", "target"), [
    (0.0005, "critical", 0.999),  # 1 - 2 x 0.05%: half the budget left at the normal rate
    (0.0043, "standard", 0.9914),  # 99.14%
    (0.0021, "standard", 0.9958),  # 99.58%
    (0.0211, "standard", 0.955),  # a 97.89% baseline proposes 95.5%: 95.78%, rounded down to a 0.5-point step
])
def test_a_target_from_a_baseline_leaves_half_the_budget_rounded_down(baseline, tier, target):
    """The heuristics' target from a baseline is on the steps a sample's is, rounded down, so never
    leaving less than half the budget at the normal rate. It was rounded to the nearest 4 places."""
    assert heuristic_availability_target(0.0, baseline, 0.0, tier)[0] == target


def test_a_target_from_a_sample_and_one_from_a_baseline_round_down_alike():
    """0.027% failing: 99.946% leaves half the budget, 99.94% to the steps, whether the rate is what a
    sample supports at 95% or a baseline. A baseline's was rounded to the nearest, 99.95%, which would
    leave less than half."""
    from_a_sample, supported = heuristic_availability_target(0.00027, None, 0.0, "critical")
    from_a_baseline, _ = heuristic_availability_target(0.0, 0.00027, 0.0, "critical")

    assert (from_a_sample, from_a_baseline) == (0.9994, 0.9994)
    assert from_a_sample <= supported


# --- a suggestion from a shifted baseline ------------------------------------------------------------


@pytest.mark.parametrize(("baseline", "suggested"), [
    (0.004, 0.985),  # 3 x 0.40% allows 1.2%, leaving 98.8%: the step under it, never 98.8%
    (0.0043, 0.985),  # leaves 98.71%
    (0.00334, 0.985),  # leaves 98.998%: rounded down, never up to 99%
    (0.00667, 0.975),  # leaves 97.999%, not 98%
    (0.0033, 0.9901),  # leaves 99.01%: over 99%, to 0.01 points
    (0.00041, 0.9987),  # leaves 99.877%: rounded down to 0.01 points, not to 99.88%
    (0.001, 0.997),
    (0.03, 0.91),
    (0.0334, 0.9),  # leaves 89.98%, under the 90% an SLO accepts: held to it
    (0.05, 0.9),
    (0.0, 0.9999),  # leaves 100%, which leaves no budget: held to 99.99%
    (0.000001, 0.9999),
])
def test_a_suggested_target_from_a_baseline_shift_is_rounded_down_onto_the_steps(baseline, suggested):
    """A recommendation's or a warning's suggested availability target allows 3 times the week's
    average error rate, rounded down onto the agent's steps, between 90% and 99.99%."""
    assert _target_for_baseline("availability", baseline) == suggested


def test_no_suggested_target_from_a_baseline_shift_is_off_the_steps_or_over_what_it_allows():
    """Every average error rate from 0% to 6%, 0.0003 points apart: the suggestion is on the steps,
    between 90% and 99.99%, never over what 3 times the rate allows, and the highest step that isn't."""
    for i in range(20_001):
        baseline = i * 0.000003
        suggested = _target_for_baseline("availability", baseline)
        allows = round((1.0 - 3 * baseline) * 10_000, 6)  # in 0.01-point units, as the steps count
        units = round(suggested * 10_000)
        assert on_the_steps(suggested) and suggested == units / 10_000, baseline
        assert units <= max(allows, 9_000), baseline
        next_step = units + (1 if units >= 9_900 else 50)
        assert units == 9_999 or (units == 9_000 and allows < 9_000) or next_step > allows, baseline


# --- 98.26% ------------------------------------------------------------------------------------------


async def test_an_llms_99_over_a_sample_of_98_26_gives_way_to_the_heuristics_96_5(monkeypatch):
    """1,600 failed of 100,000 standard-tier requests support 98.26%, and are below 99.5%: the sample
    decides it. The LLM is told 98% is the most on the steps. Its 99% can't come down to 98.26%, off
    the steps, nor to 98% as "the most that … support": the card is the heuristics' 96.5%, which
    leaves half the budget at the 1.74% the sample allows, in their words."""
    llm = _answering(monkeypatch, _llm_availability(0.99))

    [proposal] = _availability(await _proposals(_operation(100_000, 1_600)))

    assert 0.9826 <= 1 - error_rate_upper_bound(1_600, 100_000) < 0.9827
    assert proposal["target"] == 0.965
    assert proposal["reasoning"].startswith(
        "Availability SLO based on 1,600 failed of 100,000 requests: at 95% confidence the error rate is at most 1.74%. "
        "The target leaves at least half its error budget at that rate, rounded down to a 0.5-point step."
    )
    assert FROM_THE_LLM not in proposal["reasoning"] and "Lowered" not in proposal["reasoning"]
    [asked] = llm.sent["operations"]
    assert asked["sample"]["max_availability"] == 0.98


async def test_the_heuristics_give_the_same_sample_96_5(heuristics_only):
    [proposal] = _availability(await _proposals(_operation(100_000, 1_600)))

    assert proposal["target"] == 0.965
    assert "The target leaves at least half its error budget at that rate, rounded down to a 0.5-point step." in (
        proposal["reasoning"]
    )


@pytest.mark.parametrize(("requests", "failed", "tier", "llm_target", "target"), [
    (4_000, 0, "standard", 0.9871, 0.9977),  # under the cap, 99.88%, but off the steps
    (20_000, 20, "standard", 0.9871, 0.9964),
    (100_000, 1_600, "standard", 0.9799, 0.965),  # under the cap, 98%, off the steps
    (700, 0, "background", 0.97123, 0.985),  # 97.12% to 4 places
    (100_000, 1_600, "standard", 0.99, 0.965),  # over a cap of 98% where 98.26% is supported
])
async def test_an_llms_target_off_the_steps_gives_way_to_the_heuristics(
    monkeypatch, requests, failed, tier, llm_target, target,
):
    _answering(monkeypatch, _llm_availability(llm_target))

    [proposal] = _availability(await _proposals(_operation(requests, failed, tier=tier)))

    assert proposal["target"] == target
    assert proposal["reasoning"].startswith(f"Availability SLO based on {failed:,} failed of {requests:,} requests")
    assert FROM_THE_LLM not in proposal["reasoning"]


@pytest.mark.parametrize(("requests", "failed", "llm_target", "target"), [
    (4_000, 0, 0.995, 0.995),
    (100_000, 1_600, 0.98, 0.98),
    (4_000, 0, 0.99555, 0.9956),  # to 4 places, as every card shows a target
])
async def test_an_llms_target_on_the_steps_is_its_own(monkeypatch, requests, failed, llm_target, target):
    _answering(monkeypatch, _llm_availability(llm_target))

    [proposal] = _availability(await _proposals(_operation(requests, failed)))

    assert proposal["target"] == target
    assert proposal["reasoning"].startswith(FROM_THE_LLM)
    assert "Lowered" not in proposal["reasoning"]


# --- the QA's numbers under the steps ----------------------------------------------------------------


@pytest.mark.parametrize(("requests", "failed", "tier", "target"), [
    (182, 0, "standard", None),  # the QA's card: held, 1 - U is 97.56%
    (5_337, 8, "standard", 0.9929),  # by the time it was accepted: 1 - U is 99.648%
    (1_000, 16, "standard", None),  # held: 93.5% from the bound against 96.5% from the measured rate
    (10_000, 160, "standard", None),  # held: 95.5% from the bound against 96.5%
    (700, 0, "standard", None),  # held: a clean standard sample decides at 901
    (700, 0, "background", 0.985),  # 1 - U is 99.35%: 98.5% leaves half the budget at the bound
    (1_000, 0, "background", 0.99),  # the background ceiling
])
async def test_the_qas_numbers_under_the_steps(heuristics_only, requests, failed, tier, target):
    proposals = _availability(await _proposals(_operation(requests, failed, tier=tier)))

    assert [p["target"] for p in proposals] == ([] if target is None else [target])


@pytest.mark.parametrize(("requests", "tier", "llm_target", "target", "sentence"), [
    # 99.887%: a standard-tier operation's sample decides at 901, and the tier's ceiling is 99.9%
    (4_000, "standard", 0.999, 0.9988, "Lowered from 99.9% to 99.88%, the most that 0 failed of 4,000 requests support at 95% confidence."),
    # 99.955%: a critical-tier one's at 4,512, and the tier's ceiling is 99.99%
    (10_000, "critical", 0.9999, 0.9995, "Lowered from 99.99% to 99.95%, the most that 0 failed of 10,000 requests support at 95% confidence."),
])
async def test_an_llms_target_on_clean_requests_comes_down_to_what_they_support(
    monkeypatch, requests, tier, llm_target, target, sentence,
):
    """Over 99% the cap is 1 - U to 4 places, the most the requests support. Where that is under the
    tier's ceiling, the sample is what holds the target, and the LLM's comes down to it, saying so."""
    llm = _answering(monkeypatch, _llm_availability(llm_target))

    [proposal] = _availability(await _proposals(_operation(requests, 0, tier=tier)))

    assert proposal["target"] == target
    assert proposal["reasoning"] == f"{FROM_THE_LLM} {sentence}"
    [asked] = llm.sent["operations"]
    assert asked["sample"]["max_availability"] == target


# --- the tier's ceiling ------------------------------------------------------------------------------
#
# The agent's own proposal never goes over its tier's ceiling (99.99% critical, 99.9% standard, 99%
# background), and neither does an LLM's. Where the ceiling is lower than what the sample supports,
# it's the ceiling that holds the target, and "the most that … support" would be untrue of it: an
# LLM's target over the ceiling gives way to the heuristics' proposal, which says what set it.


async def test_an_llms_999_over_the_background_ceiling_gives_way_to_the_heuristics_99(monkeypatch):
    """0 failed of 1,000 background-tier requests support 99.54%, over the background tier's 99%. The
    LLM is told 99% is the most, and its 99.9% becomes the heuristics' 99%, not 99.54%."""
    llm = _answering(monkeypatch, _llm_availability(0.999))

    [proposal] = _availability(await _proposals(_operation(1_000, 0, tier="background")))

    assert proposal["target"] == 0.99
    assert proposal["reasoning"].startswith(
        "Availability SLO based on 0 failed of 1,000 requests: at 95% confidence the error rate is at most 0.46%. "
        "The target leaves at least half its error budget at that rate, capped at the background tier maximum."
    )
    assert FROM_THE_LLM not in proposal["reasoning"] and "Lowered" not in proposal["reasoning"]
    [asked] = llm.sent["operations"]
    assert asked["sample"]["max_availability"] == 0.99


@pytest.mark.parametrize(("requests", "tier", "llm_target", "target"), [
    (10_000, "background", 0.995, 0.99),  # under the 99.95% the sample supports, over the 99% ceiling
    (72_000, "standard", 0.9995, 0.999),  # under the 99.99% the sample supports, over the 99.9% ceiling
    (72_000, "standard", 1.0, 0.999),
    (100_000, "critical", 1.0, 0.9999),  # the sample supports the ceiling itself: the ceiling holds it too
])
async def test_an_llms_target_over_its_tiers_ceiling_gives_way_to_the_heuristics(
    monkeypatch, requests, tier, llm_target, target,
):
    llm = _answering(monkeypatch, _llm_availability(llm_target))

    [proposal] = _availability(await _proposals(_operation(requests, 0, tier=tier)))

    assert proposal["target"] == target
    assert proposal["reasoning"].startswith(
        f"Availability SLO based on 0 failed of {requests:,} requests: at 95% confidence the error rate is at most"
    )
    assert f"The target leaves at least half its error budget at that rate, capped at the {tier} tier maximum." in proposal["reasoning"]
    assert FROM_THE_LLM not in proposal["reasoning"] and "Lowered" not in proposal["reasoning"]
    [asked] = llm.sent["operations"]
    assert asked["sample"]["max_availability"] == target


async def test_an_llms_target_at_its_tiers_ceiling_is_its_own(monkeypatch):
    _answering(monkeypatch, _llm_availability(0.99))

    [proposal] = _availability(await _proposals(_operation(10_000, 0, tier="background")))

    assert (proposal["target"], proposal["reasoning"]) == (0.99, FROM_THE_LLM)


# --- the re-check ------------------------------------------------------------------------------------


async def test_a_recheck_lowers_a_card_onto_a_step(heuristic_slo_agent, memory_telemetry_store):
    """A pending 99% on a first day whose requests so far, 96 failed of 10,000, support 98.71%: the
    hourly re-check brings it to 97%, which leaves half the budget at the 1.29% they allow."""
    await seed_operation(history=False)
    await write_traffic(
        memory_telemetry_store, SERVICE, OPERATION, requests=10_000, errors=96,
        at=datetime.now(timezone.utc) - timedelta(minutes=30),
    )
    card = SloProposal(
        id=str(ULID()), agent_id="slo-agent", service_name=SERVICE, operation_name=OPERATION,
        slo_type=SloType.AVAILABILITY, proposed_target=0.99, reasoning="Made from the first requests.",
        observed_baseline=1.0, headroom_pct=0.1, created_at=datetime.now(timezone.utc) - timedelta(minutes=61),
        provisional=True, data_hours=0.5,
    )
    await storage.save_slo_proposal(card)

    await heuristic_slo_agent.run_cycle()

    stored = await storage.get_slo_proposal(card.id)
    assert stored.rechecked_at is not None
    assert stored.proposed_target == 0.97
    assert "96 failed of 10,000 requests" in stored.reasoning
