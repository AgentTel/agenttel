"""An availability target with no baseline rests on the store's own sample, so it's one that sample
supports at 95% confidence.

The fresh-install QA (4 Dec): the demo's storefront GET /products was proposed 99.9% from 182 requests
with no failures, 70 s of traffic. It fails about 0.15% of requests (8 of 5,337 by the time it was
accepted), so the accepted SLO showed 0% of its budget left and a 1.41x burn within seconds.

    no baseline error rate ──▶ the sample: the SLI's requests and failures so far, else the
                               aggregator window's spans at their error rate
        ├─ every availability target, the heuristics' and an LLM's, at most 1 − U, U the sample's
        │  95% upper bound on the error rate, one that holds however often the growing sample is
        │  read (a confidence sequence; 0 failures: about 4.5/n)
        ├─ no proposal while the sample can't say which side of its tier's lowest typical target
        │  (99.9% critical, 99.5% standard, 95% background) the operation is on; below it, none
        │  until its target is measured to a step
        └─ a pending card on under a day of data is re-checked hourly, by the same bound: the
           target comes down to what the sample supports, and rises as the sample grows
    a baseline (the SLI's normal, or the SDK's) ──▶ not the sample: the target the baseline's rate gives

The UPPER_ constants are a single look's 95% bounds (Clopper-Pearson: scipy.stats.beta.ppf's), to the
digits shown. The agent's bound is wider, so a target it allows is under 1 − each of them too.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from ulid import ULID

from agenttel_server.agents.slo import agent as slo_agent_module
from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.agents.slo.benchmarks import heuristic_availability_target, nines_label
from agenttel_server.agents.slo.recheck import recheck_due, recheck_every
from agenttel_server.agents.slo.sample import error_rate_upper_bound
from agenttel_server.data.storage import storage
from agenttel_server.models.slo import SloProposal, SloType
from agenttel_server.platform.llm.base import LLMResponse
from agenttel_server.platform.slo.proposals import budget_left_at
from tests.sli_traffic import OPERATION, SERVICE, seed_operation, write_traffic

# The QA's numbers: the card's sample when it was proposed, and the operation's rate by the time it
# was accepted ("8 bad of 5,337 since 10:17").
QA_REQUESTS, QA_FAILED = 182, 0
LATER_REQUESTS, LATER_FAILED = 5337, 8
REAL_SHARE = 1 - LATER_FAILED / LATER_REQUESTS  # about 99.85% good

UPPER_0_OF_182 = 1 - 0.05 ** (1 / 182)  # 1.63%: the rule of three's exact form (the agent's: 2.44%)
UPPER_8_OF_5337 = 0.00270300704349857
UPPER_16_OF_1000 = 0.02420022583124934


def _operation(requests: float, failed: float, *, name: str = "GET /products", tier: str = "standard", **extra) -> dict:
    """One operation as observe() reports it: the aggregator window's span count and error rate."""
    return {
        "service": "storefront", "operation": name, "tier": tier,
        "error_rate": failed / requests, "latency_p99_ms": 120.0, "throughput_rpm": 156.0,
        "computed_span_count": float(requests), **extra,
    }


@pytest.fixture
def heuristics_only(monkeypatch):
    def no_llm(*args, **kwargs):
        raise RuntimeError("no LLM in this test")

    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", no_llm)


class _LLM:
    """Answers with fixed proposals and keeps the data it was sent."""

    def __init__(self, *proposals: dict) -> None:
        self._content = json.dumps({"proposals": list(proposals)})
        self.sent: dict | None = None

    async def analyze(self, system_prompt, data, question, max_tokens=2048):
        self.sent = data
        return LLMResponse(content=self._content, model="fake", usage={})


def _llm_availability(target: float, operation: str = "GET /products") -> dict:
    return {
        "service": "storefront", "operation": operation, "type": "availability", "target": target,
        "baseline": 1.0, "headroom_pct": 0.1, "reasoning": "From the LLM.", "confidence": 0.5,
    }


async def _proposals(*entries: dict) -> list[dict]:
    return (await SloAgent().reason({"services": list(entries), "budgets": []}))["proposals"]


def _availability(proposals: list[dict]) -> list[dict]:
    return [p for p in proposals if p["type"] == "availability"]


# --- the QA case -------------------------------------------------------------------------------------


async def test_the_qa_sample_gets_no_availability_proposal_yet(heuristics_only):
    """182 clean requests support at least 97.55% at 95%: they can't tell a 99.5% operation from a
    98% one, so availability waits. Latency goes by its own rules."""
    proposals = await _proposals(_operation(QA_REQUESTS, QA_FAILED))

    assert _availability(proposals) == []
    assert {p["type"] for p in proposals} == {"latency"}


def test_an_error_free_small_sample_is_not_given_the_tier_ceiling():
    """What the heuristics make of the QA's sample, as a re-check of a pending card would: not 99.9%,
    and no more than the sample supports."""
    [proposal] = _availability(SloAgent()._heuristic_proposals([_operation(QA_REQUESTS, QA_FAILED)]))

    assert proposal["target"] < 0.999
    assert proposal["target"] <= 1 - UPPER_0_OF_182


def test_the_qa_samples_target_leaves_budget_at_the_real_rate():
    """At the operation's real 0.15% the target from the QA's sample keeps most of its budget, where
    99.9% had none."""
    [proposal] = _availability(SloAgent()._heuristic_proposals([_operation(QA_REQUESTS, QA_FAILED)]))

    assert budget_left_at(proposal["target"], REAL_SHARE) >= 0.9
    assert budget_left_at(0.999, REAL_SHARE) == 0.0  # what was proposed


async def test_the_qa_operation_is_proposed_once_its_sample_decides_it(heuristics_only):
    """By the time the QA accepted it, 8 failures in 5,337 requests: at most 0.36% at 95% however often
    they were read, so the target is at most 99.64%, and the real 0.15% leaves budget."""
    [proposal] = _availability(await _proposals(_operation(LATER_REQUESTS, LATER_FAILED)))

    assert proposal["target"] <= 1 - UPPER_8_OF_5337
    assert budget_left_at(proposal["target"], REAL_SHARE) > 0.4
    assert "8 failed of 5,337 requests: at 95% confidence the error rate is at most 0.36%" in proposal["reasoning"]


@pytest.mark.parametrize(("requests", "failed", "tier", "target", "shaped"), [
    # The QA operation's card: 99.29%, which leaves half the budget at the 0.35% the bound allows. Its
    # tier's maximum is 99.9%, so it isn't "capped at the standard tier maximum".
    (5_337, 8, "standard", 0.9929, "with variance-adjusted headroom."),
    (1_000, 0, "standard", 0.9909, "with variance-adjusted headroom."),
    (72_000, 3, "standard", 0.999, "capped at the standard tier maximum."),
    (72_000, 3, "critical", 0.9997, "with variance-adjusted headroom."),
    (40_000, 310, "standard", 0.98, "with headroom."),  # 99.07% supported; 98% leaves half at 0.93%
    (100_000, 1_600, "standard", 0.965, "with variance-adjusted headroom, rounded down to a 0.5-point step."),
])
async def test_a_sample_cards_reasoning_says_what_set_its_target(heuristics_only, requests, failed, tier, target, shaped):
    [proposal] = _availability(await _proposals(_operation(requests, failed, tier=tier)))

    assert proposal["target"] == target
    assert f"The target allows that much, {shaped}" in proposal["reasoning"]
    if "maximum" not in shaped:
        assert "maximum" not in proposal["reasoning"]


# --- the rule ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(("tier", "requests", "target"), [
    ("standard", 10_000, 0.999),
    ("critical", 100_000, 0.9999),  # 0.0045% at most: 99.99% leaves half the budget at that
    ("background", 1_000, 0.99),
])
async def test_a_large_clean_sample_still_gets_the_tiers_target(heuristics_only, tier, requests, target):
    [proposal] = _availability(await _proposals(_operation(requests, 0, tier=tier)))

    assert proposal["target"] == target


async def test_a_small_sample_below_the_tiers_range_gets_no_card_yet(heuristics_only):
    """Not yet: 3 failed of 90 (96.7% measured) support no target an SLO accepts, 4 of 120 can't yet be
    told from a 99.5% operation, and 16 of 1,000 are below 99.5% but would make 93.5% where the
    measured rate makes 96.5%, as 160 of 10,000 would make 95.5%. An accepted target stays where it was
    set, so the card waits."""
    proposals = await _proposals(
        _operation(90, 3, name="POST /login"), _operation(120, 4, name="POST /payments"),
        _operation(1_000, 16, name="POST /cart"), _operation(10_000, 160, name="POST /orders"),
    )

    assert _availability(proposals) == []


async def test_a_sample_below_the_tiers_range_is_proposed_once_its_target_is_measured_to_a_step(heuristics_only):
    """1,600 failures in 100,000: the target from the 95% bound (1.74%) is 96.5%, as is the one from the
    measured 1.6%, and no more than the 98.26% the sample supports."""
    [proposal] = _availability(await _proposals(_operation(100_000, 1_600, name="POST /login")))

    assert proposal["target"] <= 1 - error_rate_upper_bound(1_600, 100_000)
    assert proposal["target"] == 0.965
    assert heuristic_availability_target(0.016, None, 0.0, "standard")[0] == 0.965
    assert "The target allows that much, with variance-adjusted headroom, rounded down to a 0.5-point step." in (
        proposal["reasoning"]
    )


async def test_an_llms_target_is_lowered_to_what_the_sample_supports(monkeypatch):
    llm = _LLM(_llm_availability(0.999))
    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda *a, **k: llm)
    supported = 0.9954  # 1 − 0.4502%: test_slo_sample_bounds

    [proposal] = _availability(await _proposals(_operation(1_000, 0)))

    assert proposal["target"] == supported
    assert proposal["reasoning"].endswith(
        "Lowered from 99.9% to 99.54%, the most that 0 failed of 1,000 requests support at 95% confidence."
    )
    [asked] = llm.sent["operations"]
    assert asked["sample"] == {"requests": 1_000, "failed": 0, "max_availability": supported}


async def test_an_llms_target_within_what_the_sample_supports_is_kept(monkeypatch):
    llm = _LLM(_llm_availability(0.995))
    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda *a, **k: llm)

    [proposal] = _availability(await _proposals(_operation(1_000, 0)))

    assert proposal["target"] == 0.995
    assert "Lowered" not in proposal["reasoning"]


async def test_a_baseline_keeps_its_target_on_a_small_sample(heuristics_only):
    """With a baseline nothing rests on the sample: the target is the one the baseline's rate gives,
    however few requests the sample has."""
    entry = _operation(60, 0, baseline_error_rate=0.0015)
    expected, _ = heuristic_availability_target(0.0, 0.0015, 0.0, "standard")

    [proposal] = _availability(await _proposals(entry))

    assert proposal["target"] == expected
    assert "normal error rate 0.15%" in proposal["reasoning"]


async def test_an_llms_target_on_a_baseline_isnt_capped(monkeypatch):
    llm = _LLM(_llm_availability(0.999))
    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda *a, **k: llm)

    [proposal] = _availability(await _proposals(_operation(60, 0, baseline_error_rate=0.0005)))

    assert proposal["target"] == 0.999
    assert "sample" not in llm.sent["operations"][0]


async def test_the_sample_is_what_the_slo_would_count(heuristics_only, memory_telemetry_store):
    """Where the store answers, the sample is the SLI's requests so far, not the aggregator's spans:
    1,000 clean requests, whatever every span's 30% says."""
    await write_traffic(memory_telemetry_store, "storefront", "GET /products", requests=1_000)
    entry = _operation(60, 18)  # every span: 18 of 60 failed

    [proposal] = _availability(await _proposals(entry))

    assert proposal["target"] <= 1 - (1 - 0.05 ** (1 / 1_000))
    assert proposal["reasoning"].startswith(
        "Availability SLO based on 0 failed of 1,000 requests: at 95% confidence the error rate is at most 0.46%."
    )


# --- the re-check ------------------------------------------------------------------------------------


async def _three_hours(store, requests_an_hour: float, failed_share: float = 0.0015) -> None:
    now = datetime.now(timezone.utc)
    for h in range(3):
        await write_traffic(
            store, SERVICE, OPERATION, requests=requests_an_hour, errors=requests_an_hour * failed_share,
            at=now - timedelta(hours=h, minutes=1),
        )


async def test_the_recheck_brings_a_target_to_its_sample_and_raises_it_as_the_sample_grows(
    heuristic_slo_agent, memory_telemetry_store,
):
    """A pending 99.9% made under the old rule, 3 hours of 0.15% failures behind it and no baseline
    yet: the re-check lowers it to what 1,800 requests support. A day later the same hours hold 33
    times the requests, and the re-check raises it."""
    await seed_operation(history=False)
    await _three_hours(memory_telemetry_store, 600)
    proposal = SloProposal(
        id=str(ULID()), agent_id="slo-agent", service_name=SERVICE, operation_name=OPERATION,
        slo_type=SloType.AVAILABILITY, proposed_target=0.999, reasoning="Proposed under the old rule.",
        observed_baseline=1.0, headroom_pct=0.1, created_at=datetime.now(timezone.utc) - timedelta(days=2),
        provisional=True, data_hours=0.0,
    )
    await storage.save_slo_proposal(proposal)

    await heuristic_slo_agent.run_cycle()
    first = await storage.get_slo_proposal(proposal.id)
    assert first.rechecked_at is not None
    assert first.previous_target == 0.999
    assert first.proposed_target < 0.9985  # 0.15% failures: 99.9% was never supported
    assert budget_left_at(first.proposed_target, 1 - 0.0015) > 0.2

    await _three_hours(memory_telemetry_store, 19_400)
    first.rechecked_at = datetime.now(timezone.utc) - timedelta(hours=25)
    await storage.save_slo_proposal(first)
    await heuristic_slo_agent.run_cycle()
    second = await storage.get_slo_proposal(proposal.id)
    assert second.proposed_target > first.proposed_target
    assert budget_left_at(second.proposed_target, 1 - 0.0015) > 0


def _card(slo_type: SloType, target: float, made: timedelta, data_hours: float, **fields) -> SloProposal:
    return SloProposal(
        id=str(ULID()), agent_id="slo-agent", service_name=SERVICE, operation_name=OPERATION, slo_type=slo_type,
        proposed_target=target, reasoning="Made from the first requests.", headroom_pct=0.1,
        observed_baseline=1.0 if slo_type == SloType.AVAILABILITY else 100.0, observed_share=1.0,
        created_at=datetime.now(timezone.utc) - made, provisional=True, data_hours=data_hours, **fields,
    )


async def test_a_first_day_card_is_rechecked_hourly_and_rises_with_its_sample(
    heuristic_slo_agent, memory_telemetry_store,
):
    """A card made an hour ago from 5,000 clean requests (99.81%, critical tier) would otherwise read
    that until the next day, whatever came in meanwhile; what a person accepts on day one is what the
    sample supports by then. 100,000 clean requests support the critical tier's 99.99% with half its
    budget left."""
    await seed_operation(history=False)
    now = datetime.now(timezone.utc)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=5_000, at=now - timedelta(minutes=70))
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=95_000, at=now - timedelta(minutes=2))
    card = _card(SloType.AVAILABILITY, 0.9981, made=timedelta(minutes=61), data_hours=0.2)
    latency = _card(SloType.LATENCY, 250.0, made=timedelta(minutes=61), data_hours=0.2)
    for proposal in (card, latency):
        await storage.save_slo_proposal(proposal)

    await heuristic_slo_agent.run_cycle()

    stored = await storage.get_slo_proposal(card.id)
    assert stored.rechecked_at is not None
    assert stored.proposed_target == 0.9999
    assert stored.previous_target == 0.9981
    assert "0 failed of 100,000 requests" in stored.reasoning
    # Latency is re-checked daily, as before.
    assert (await storage.get_slo_proposal(latency.id)).rechecked_at is None


# --- no industry comparison beside a sample ------------------------------------------------------------
#
# A target resting on a sample is the most that sample supports, to the agent's steps. Beside it, the
# industry's typical target would read as one to raise it to, which the sample can't back. So none of
# the paths to such a card adds the comparison: the heuristics (a new card, the hourly second look, a
# card in place of an LLM's, every re-check), an LLM's own target kept, or one lowered to the sample.
# The nines label is a sentence of its own, and stays. A target from a baseline keeps both.

INDUSTRY = "industry typical"


async def test_a_sample_cards_reasoning_leaves_out_the_industry_comparison(heuristics_only):
    [proposal] = _availability(await _proposals(_operation(LATER_REQUESTS, LATER_FAILED)))

    assert proposal["reasoning"] == (
        "Availability SLO based on 8 failed of 5,337 requests: at 95% confidence the error rate is at most 0.36%. "
        "The target allows that much, with variance-adjusted headroom. ~99.29% (5h 6m of downtime per 30 days)."
    )
    assert "industry_comparison" not in proposal


@pytest.mark.parametrize("tier", ["critical", "standard", "background"])
@pytest.mark.parametrize(("requests", "failed"), [(901, 0), (5_337, 8), (10_000, 160), (40_000, 310), (72_000, 3)])
def test_no_heuristic_target_on_a_sample_is_compared_with_the_industry(tier, requests, failed):
    """What the heuristics give a card, a second look and a re-check: the nines label ends it."""
    proposals = _availability(SloAgent()._heuristic_proposals([_operation(requests, failed, tier=tier)]))

    assert proposals
    for proposal in proposals:
        assert INDUSTRY not in proposal["reasoning"] and "industry_comparison" not in proposal
        assert proposal["reasoning"].endswith(f" {nines_label(proposal['target'])}.")


async def test_the_heuristics_card_in_place_of_an_llms_leaves_out_the_industry_comparison(monkeypatch):
    """An LLM's 98.71% on 0 failed of 4,000 requests is off the agent's steps: the card is the
    heuristics' 99.77%, with no comparison."""
    llm = _LLM(_llm_availability(0.9871))
    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda *a, **k: llm)

    [proposal] = _availability(await _proposals(_operation(4_000, 0)))

    assert proposal["target"] == 0.9977
    assert proposal["reasoning"] == (
        "Availability SLO based on 0 failed of 4,000 requests: at 95% confidence the error rate is at most 0.12%. "
        "The target allows that much, with variance-adjusted headroom. ~99.77% (1h 39m of downtime per 30 days)."
    )


@pytest.mark.parametrize(("llm_target", "target", "reasoning"), [
    (0.995, 0.995, "From the LLM."),  # on the steps, under what the sample supports: the LLM's own
    (0.999, 0.9954, "From the LLM. Lowered from 99.9% to 99.54%, the most that 0 failed of 1,000 requests support at 95% confidence."),
])
async def test_an_llms_card_on_a_sample_gets_no_industry_comparison(monkeypatch, llm_target, target, reasoning):
    llm = _LLM(_llm_availability(llm_target))
    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda *a, **k: llm)

    [proposal] = _availability(await _proposals(_operation(1_000, 0)))

    assert (proposal["target"], proposal["reasoning"]) == (target, reasoning)


async def test_a_recheck_of_a_sample_card_leaves_out_the_industry_comparison(heuristic_slo_agent, memory_telemetry_store):
    """A pending 99% on its first day, 96 failed of 10,000 requests so far: the hourly re-check gives
    97%, in the heuristics' words, with no comparison."""
    await seed_operation(history=False)
    await write_traffic(
        memory_telemetry_store, SERVICE, OPERATION, requests=10_000, errors=96,
        at=datetime.now(timezone.utc) - timedelta(minutes=30),
    )
    card = _card(SloType.AVAILABILITY, 0.99, made=timedelta(minutes=61), data_hours=0.5)
    await storage.save_slo_proposal(card)

    await heuristic_slo_agent.run_cycle()

    stored = await storage.get_slo_proposal(card.id)
    assert stored.rechecked_at is not None and stored.proposed_target == 0.97
    assert stored.reasoning.startswith(
        "Availability SLO based on 96 failed of 10,000 requests: at 95% confidence the error rate is at most 1.29%. "
        "The target allows that much, with variance-adjusted headroom, rounded down to a 0.5-point step. "
        "~97.00% (21h 36m of downtime per 30 days)."
    )
    assert INDUSTRY not in stored.reasoning


async def test_a_baseline_cards_reasoning_still_compares_with_the_industry(heuristics_only):
    [proposal] = _availability(await _proposals(_operation(60, 0, baseline_error_rate=0.0015)))

    assert proposal["reasoning"].startswith("Availability SLO based on normal error rate 0.15%")
    assert f"{nines_label(proposal['target'])}. Target 99.70% is below {INDUSTRY} (99.90%) for standard tier." in (
        proposal["reasoning"]
    )
    assert proposal["industry_comparison"].startswith(f"Target 99.70% is below {INDUSTRY}")


def test_only_a_first_day_availability_card_is_due_hourly():
    now = datetime.now(timezone.utc)
    hour = timedelta(hours=1, minutes=1)

    assert recheck_due(_card(SloType.AVAILABILITY, 0.995, made=hour, data_hours=3.0), now)
    assert not recheck_due(_card(SloType.AVAILABILITY, 0.995, made=timedelta(minutes=59), data_hours=3.0), now)
    assert not recheck_due(_card(SloType.AVAILABILITY, 0.995, made=hour, data_hours=30.0), now)  # a baseline's
    assert not recheck_due(_card(SloType.AVAILABILITY, 0.995, made=hour, data_hours=3.0, target_edited=True), now)
    assert not recheck_due(_card(SloType.LATENCY, 250.0, made=hour, data_hours=3.0), now)
    assert recheck_every(_card(SloType.AVAILABILITY, 0.995, made=hour, data_hours=3.0)) == timedelta(hours=1)
    assert recheck_every(_card(SloType.AVAILABILITY, 0.995, made=hour, data_hours=3.0), timedelta(minutes=30)) == (
        timedelta(minutes=30)
    )
