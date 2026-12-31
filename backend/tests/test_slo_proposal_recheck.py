"""SLO proposals that stay honest.

    pending proposal, a day since its last check ──▶ re-checked against today's data:
        target, baseline, headroom, reasoning, data_hours, provisional, met_pct, risk,
        rechecked_at (every time), previous_target (only on a > 5 % move)
    a target the model proposed ──▶ kept, with its reasoning, until the agent's own target on
        today's data moves > 5 % from what it was when the card was made (agent_target)
    provisional: a field (under 24 h of data), never a sentence in the reasoning
    risk: roomy (met ≥ 99 % of hours, half the budget left) / tight (≥ 95 %) / risky
    availability ──▶ 1 − 2 × the normal error rate, rounded down onto the steps (0.5 points at or
        under 99 %): half the budget left at the normal rate

Before, a proposal made from 3 hours of data still said "Provisional: under 24
hours of data" five days later, and a 97.89 % baseline was proposed as 97.89 %.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from ulid import ULID

from agenttel_server.agents.slo import agent as slo_agent_module
from agenttel_server.agents.slo.agent import SloAgent, _still_stands
from agenttel_server.agents.slo.benchmarks import (
    heuristic_availability_target,
    heuristic_latency_target,
)
from agenttel_server.agents.slo.prompts import SLO_BUDGET_ANALYSIS_PROMPT
from agenttel_server.agents.slo.recheck import recheck_due, recheck_update
from agenttel_server.data.storage import storage
from agenttel_server.models.explanation import WordedBy
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import ProposalRisk, SloProposal, SloType
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.llm.base import LLMResponse
from agenttel_server.platform.slo.proposals import (
    budget_left_at,
    data_hours,
    headroom_pct,
    history_start,
    met_pct,
    proposal_risk,
    risk_of,
    target_moved,
)
from tests.sli_traffic import OPERATION, SERVICE, seed_operation, write_traffic

STALE_REASONING = (
    "Availability SLO based on normal error rate 0.10%. "
    "Provisional: under 24 hours of data, so this target rests on a short sample. "
    "Revisit it after a day of traffic."
)


def _ago(**delta) -> datetime:
    return datetime.now(timezone.utc) - timedelta(**delta)


async def _hourly_traffic(
    store, hours: int, error_ratio: float = 0.001, latency_ms: float = 100.0, requests: float = 600,
) -> None:
    """``hours`` hours of steady traffic up to now (``requests`` an hour), one write an hour."""
    for h in range(hours):
        await write_traffic(
            store, SERVICE, OPERATION, requests=requests, errors=requests * error_ratio, latency_ms=latency_ms,
            at=_ago(hours=h, minutes=1),
        )


async def _stale_proposal(
    slo_type: SloType, target: float, made: timedelta = timedelta(days=4), data_hours: float = 3.0, **fields,
) -> SloProposal:
    """A proposal made ``made`` ago (4 days) from ``data_hours`` (3) hours of data, never re-checked."""
    proposal = SloProposal(
        id=str(ULID()), agent_id="slo-agent", service_name=SERVICE, operation_name=OPERATION,
        slo_type=slo_type, proposed_target=target, reasoning=STALE_REASONING,
        observed_baseline=0.999 if slo_type == SloType.AVAILABILITY else 100.0, headroom_pct=0.1,
        created_at=datetime.now(timezone.utc) - made, provisional=True, data_hours=data_hours, **fields,
    )
    await storage.save_slo_proposal(proposal)
    return proposal


# --- the daily re-check ----------------------------------------------------------------------------


async def test_a_stale_provisional_proposal_is_refreshed(heuristic_slo_agent, memory_telemetry_store):
    await seed_operation(history=False)
    await _hourly_traffic(memory_telemetry_store, hours=4 * 24 + 3)
    proposal = await _stale_proposal(SloType.AVAILABILITY, 0.999)

    await heuristic_slo_agent.run_cycle()

    stored = await storage.get_slo_proposal(proposal.id)
    assert stored.status == "pending"
    assert stored.provisional is False
    assert 97 < stored.data_hours < 101  # 4 days and 3 hours, give or take the current hour
    assert stored.rechecked_at is not None
    assert "provisional" not in stored.reasoning.lower()
    assert "after a day of traffic" not in stored.reasoning
    assert stored.met_pct == 100.0  # 0.1 % errors every hour, within the target
    assert stored.risk == ProposalRisk.ROOMY  # met every hour, and 0.1 % of 0.2 % leaves half the budget
    assert stored.proposed_target == 0.998
    assert stored.observed_baseline == pytest.approx(0.999)
    assert stored.proposed_target < stored.observed_baseline


async def test_rechecked_at_is_set_every_time_previous_target_only_on_a_big_move(
    heuristic_slo_agent, memory_telemetry_store,
):
    await seed_operation(history=False)
    await _hourly_traffic(memory_telemetry_store, hours=48)
    proposal = await _stale_proposal(SloType.LATENCY, 500.0)  # far from a ~100 ms p99

    await heuristic_slo_agent.run_cycle()
    first = await storage.get_slo_proposal(proposal.id)
    assert first.previous_target == 500.0  # moved more than 5 %
    assert first.proposed_target < 150

    # A day later nothing has moved: re-checked again, and no previous target.
    first.rechecked_at = _ago(hours=25)
    await storage.save_slo_proposal(first)
    await heuristic_slo_agent.run_cycle()
    second = await storage.get_slo_proposal(proposal.id)
    assert second.rechecked_at > first.rechecked_at
    assert second.proposed_target == first.proposed_target
    assert second.previous_target is None


async def test_a_recent_proposal_isnt_rechecked_yet(heuristic_slo_agent, memory_telemetry_store):
    await seed_operation(history=False)
    await _hourly_traffic(memory_telemetry_store, hours=3)
    # Already has its share: without one it's checked at once (test_slo_proposal_availability_share.py).
    # On a day of data: on less, an availability card is checked hourly (test_slo_proposal_sample_bound.py).
    proposal = await _stale_proposal(
        SloType.AVAILABILITY, 0.95, made=timedelta(hours=5), data_hours=30.0, observed_share=0.999,
    )

    await heuristic_slo_agent.run_cycle()

    stored = await storage.get_slo_proposal(proposal.id)
    assert stored.rechecked_at is None and stored.proposed_target == 0.95


async def test_a_target_a_person_set_is_kept(client, heuristic_slo_agent, memory_telemetry_store):
    await seed_operation(history=False)
    await _hourly_traffic(memory_telemetry_store, hours=48)
    proposal = await _stale_proposal(SloType.LATENCY, 108.0)
    resp = await client.patch(f"/api/slos/proposals/{proposal.id}", json={"proposed_target": 90.0})
    assert resp.json()["data"]["target_edited"] is True
    # The backtest follows the person's target: a 90 ms target misses a ~100 ms p99 every hour.
    assert resp.json()["data"]["met_pct"] == 0.0
    assert resp.json()["data"]["risk"] == "risky"

    await heuristic_slo_agent.run_cycle()

    stored = await storage.get_slo_proposal(proposal.id)
    assert stored.rechecked_at is not None
    assert stored.proposed_target == 90.0 and stored.previous_target is None
    assert stored.provisional is False and stored.data_hours > 24
    assert "provisional" not in stored.reasoning.lower()


async def test_a_new_proposal_carries_its_evidence(heuristic_slo_agent, memory_telemetry_store):
    await seed_operation(history=False)
    await storage.record_metrics(SERVICE, OPERATION, {"computed_span_count": 600.0})  # enough to propose
    # 5 hours and the one going on: with no baseline, latency waits for 5 hourly readings
    # (test_slo_latency_first_hours). No failures, and 6,000 requests: at 0.1%, or fewer than 4,512,
    # the sample can't say whether this critical-tier operation is at 99.9%, and its availability
    # waits (test_slo_proposal_sample_bound).
    await _hourly_traffic(memory_telemetry_store, hours=6, error_ratio=0.0, requests=1_000)

    await heuristic_slo_agent.run_cycle()

    proposals = await storage.list_slo_proposals("pending")
    assert {p.slo_type for p in proposals} == {SloType.AVAILABILITY, SloType.LATENCY}
    for p in proposals:
        assert p.provisional is True
        assert 4 < p.data_hours < 7
        assert p.met_pct == 100.0
        assert p.risk == ProposalRisk.PROVISIONAL  # under a day of data, the whole budget left
        assert "provisional" not in p.reasoning.lower()


# --- the rules, one by one --------------------------------------------------------------------------


def _proposal(slo_type: SloType, target: float, **fields) -> SloProposal:
    return SloProposal(
        id="p", agent_id="slo-agent", service_name="s", operation_name="o", slo_type=slo_type,
        proposed_target=target, reasoning="r", observed_baseline=0.0, headroom_pct=0.0, **fields,
    )


@pytest.mark.parametrize(("old", "new", "moved"), [
    (100.0, 104.9, False),
    (100.0, 105.1, True),
    (100.0, 94.0, True),
    (100.0, 100.0, False),
])
def test_previous_target_only_on_a_move_over_five_percent_latency(old, new, moved):
    fresh = {"target": new, "baseline": 90.0, "headroom_pct": 10.0, "reasoning": "Evidence."}
    update = recheck_update(_proposal(SloType.LATENCY, old), fresh, [], 48.0, False, datetime.now(timezone.utc))
    assert update["previous_target"] == (old if moved else None)
    assert update["rechecked_at"]  # every re-check


@pytest.mark.parametrize(("old", "new", "moved"), [
    (0.999, 0.99895, False),  # budget 0.100 % → 0.105 %: 5 %, not more
    (0.999, 0.9989, True),  # 0.100 % → 0.110 %: 10 %
    (0.995, 0.99, True),  # the budget doubles, though the targets differ by 0.5 %
])
def test_availability_moves_are_measured_on_the_error_budget(old, new, moved):
    assert target_moved(SloType.AVAILABILITY, old, new) is moved


def test_recheck_due():
    """A card on a day of data or more waits its day (one on less: test_slo_proposal_sample_bound)."""
    now = datetime.now(timezone.utc)
    assert recheck_due(_proposal(SloType.AVAILABILITY, 0.99, created_at=now - timedelta(hours=25)), now)
    assert not recheck_due(_proposal(
        SloType.AVAILABILITY, 0.99, created_at=now - timedelta(hours=23), observed_share=0.999, data_hours=48.0,
    ), now)
    assert not recheck_due(_proposal(
        SloType.AVAILABILITY, 0.99, created_at=now - timedelta(days=9), rechecked_at=now - timedelta(hours=2),
        observed_share=0.999, data_hours=48.0,
    ), now)
    assert recheck_due(_proposal(SloType.LATENCY, 1.0, status="snoozed", snoozed_until=now - timedelta(minutes=1)), now)
    assert not recheck_due(_proposal(SloType.LATENCY, 1.0, status="snoozed", snoozed_until=now + timedelta(days=1)), now)
    assert not recheck_due(_proposal(SloType.LATENCY, 1.0, status="rejected", created_at=now - timedelta(days=9)), now)


@pytest.mark.parametrize(("met", "observed", "hours", "risk"), [
    (100.0, 0.9995, 48.0, ProposalRisk.ROOMY),  # 0.05 % errors of a 0.1 % budget: half left
    (99.0, 0.9995, 48.0, ProposalRisk.ROOMY),  # met exactly 99 %
    (100.0, 0.99949, 48.0, ProposalRisk.TIGHT),  # just under half the budget left
    (98.99, 0.9999, 48.0, ProposalRisk.TIGHT),
    (95.0, 0.9999, 48.0, ProposalRisk.TIGHT),
    (94.99, 0.9999, 48.0, ProposalRisk.RISKY),
    (100.0, 0.9999, 23.9, ProposalRisk.PROVISIONAL),  # under 24 h of data, 90% left
    (100.0, 0.9991, 23.9, ProposalRisk.RISKY),  # under 24 h of data, 10% left
    (None, 0.9999, 48.0, ProposalRisk.RISKY),  # no hour to judge
])
def test_risk_boundaries_availability(met, observed, hours, risk):
    assert proposal_risk(0.999, observed, met, hours) == risk


@pytest.mark.parametrize(("share", "risk"), [
    (1.0, ProposalRisk.ROOMY),  # nothing over the threshold: the whole budget is left
    (0.995, ProposalRisk.ROOMY),  # 0.5 % of a 1 % budget: half left
    (0.9949, ProposalRisk.TIGHT),
    (None, ProposalRisk.TIGHT),  # no histogram read: can't say it's roomy
    (0.992, ProposalRisk.TIGHT),  # 20% left
    (0.991, ProposalRisk.RISKY),  # 10% left: nearly spent
    (0.98, ProposalRisk.RISKY),  # spent on day one, with every hour's p99 within the threshold
])
def test_risk_boundaries_latency(share, risk):
    assert risk_of(SloType.LATENCY, 0.99, None, share, 99.5, 24.0) == risk
    if share is not None:
        # The share decides over the p99 backtest, whichever way it reads.
        assert risk_of(SloType.LATENCY, 0.99, None, share, 50.0, 24.0) == risk
        assert risk_of(SloType.LATENCY, 0.99, None, share, None, 24.0) == risk


def test_budget_left_at_the_observed_share():
    assert budget_left_at(0.999, 0.9995) == pytest.approx(0.5)
    assert budget_left_at(0.999, 0.998) == 0.0
    assert budget_left_at(0.99, 0.993) == pytest.approx(0.3)
    assert budget_left_at(0.99, None) is None


@pytest.mark.parametrize(("objective", "observed", "met"), [(0.999, 0.992, 100.0), (0.99, 0.9899, 100.0), (0.99, 0.98, 96.0)])
def test_a_budget_spent_on_day_one_is_risky_whatever_the_backtest_says(objective, observed, met):
    assert proposal_risk(objective, observed, met, 72.0) == ProposalRisk.RISKY


def test_met_pct_backtests_each_hour():
    hours = [
        {"error_rate": 0.0005, "latency_p99_ms": 90.0},
        {"error_rate": 0.001, "latency_p99_ms": 100.0},
        {"error_rate": 0.002, "latency_p99_ms": 120.0},
        {"error_rate": 0.0, "latency_p99_ms": 0.0},  # no latency reading this hour
    ]
    assert met_pct(hours, SloType.AVAILABILITY, 0.999) == 75.0  # 0.1 % allowed: 3 of 4 hours
    assert met_pct(hours, SloType.LATENCY, 100.0) == pytest.approx(66.67)  # 2 of the 3 hours with a p99
    assert met_pct([], SloType.LATENCY, 100.0) is None


def test_data_hours_start_at_the_first_hour_with_requests_or_the_first_sighting():
    now = datetime(2026, 10, 27, 12, 30, tzinfo=timezone.utc)
    readings = [{"timestamp": "2026-10-23T09:00:00+00:00"}, {"timestamp": "2026-10-27T11:00:00+00:00"}]
    assert history_start(readings, None, now) == datetime(2026, 10, 23, 9, tzinfo=timezone.utc)
    assert data_hours(history_start(readings, None, now), now) == 99.5
    later = datetime(2026, 10, 27, 9, tzinfo=timezone.utc)
    assert history_start(readings, later, now) == later  # a service seen since: its data starts then
    assert history_start([], None, now) == datetime(2026, 10, 27, 12, tzinfo=timezone.utc)  # this hour


# --- below 99 % availability ------------------------------------------------------------------------


def test_a_97_89_baseline_proposes_95_5():
    """2.11% failing: 95.78% leaves half the budget, rounded down to a 0.5-point step."""
    target, normal = heuristic_availability_target(0.0211, None, 0.0, "standard")
    assert normal == pytest.approx(0.9789)
    assert target == 0.955


@pytest.mark.parametrize("baseline", [0.9901, 0.99, 0.985, 0.98, 0.9789, 0.95, 0.91, 0.9001])
@pytest.mark.parametrize("tier", ["critical", "standard", "background"])
def test_low_availability_targets_sit_below_the_baseline_on_a_readable_step(baseline, tier):
    target, normal = heuristic_availability_target(1 - baseline, None, 0.0, tier)
    assert target < normal
    assert target >= 0.9
    if normal <= 0.99:
        assert round(target * 1000) % 5 == 0, target  # 97.5 %, 98 %, 98.5 %


def test_the_low_availability_proposal_says_so():
    # On a baseline: with none, the target rests on a sample, and says so (test_slo_proposal_sample_bound).
    entry = {
        "service": "svc", "operation": "GET /x", "tier": "standard", "error_rate": 0.0211, "baseline_error_rate": 0.0211,
        "latency_p99_ms": 0,
    }
    [availability] = SloAgent()._heuristic_proposals([entry])
    assert availability["target"] == 0.955
    assert availability["baseline"] == pytest.approx(0.9789)
    assert "95.50%" in availability["reasoning"]
    assert availability["reasoning"].startswith(
        "Availability SLO based on normal error rate 2.11%. The target leaves at least half its error budget at the "
        "normal error rate, rounded down to a 0.5-point step. ~95.50%"
    )


# --- a target the model proposed stands until the data move ------------------------------------------
#
# The re-check works the agent's own target out on today's data and gives it to a card whose target is
# the agent's. A card whose target the model proposed keeps it, its words and its headroom while the
# agent's own target on today's data is where it was when the card was made (``agent_target``, within the
# 5% of ``target_moved``): only its evidence is refreshed. Once the agent's own moves, the data have, and
# the card takes it, as any other card does. Before, the model's 99.95% on an SDK baseline became the
# agent's 99.9% at the first hourly re-check with nothing new in the data, said "changed since proposed",
# lost the model's reasoning, and an hour later nothing on it said the model had proposed anything else.

MODEL_SAID = "From the model."


class _Model:
    """Proposes these for the operation; any other question fails, so decide() submits them all."""

    def __init__(self, *proposals: dict) -> None:
        self.proposals = list(proposals)

    async def analyze(self, system_prompt, data, question, max_tokens=2048):
        if question != SLO_BUDGET_ANALYSIS_PROMPT:
            raise RuntimeError("decide() then submits them all")
        return LLMResponse(content=json.dumps({"proposals": self.proposals}), model="fake", usage={})


def _models_availability(target: float) -> dict:
    return {
        "service": SERVICE, "operation": OPERATION, "type": "availability", "target": target, "baseline": 0.9998,
        "headroom_pct": 0.05, "reasoning": MODEL_SAID, "confidence": 0.8,
    }


def _models_latency(target: float) -> dict:
    return {
        "service": SERVICE, "operation": OPERATION, "type": "latency", "target": target, "baseline": 100.0,
        "headroom_pct": 50.0, "reasoning": MODEL_SAID, "confidence": 0.8,
    }


async def _sdk_operation(tier: str = "standard", error_rate: float = 0.0002, p99: float = 100.0) -> None:
    """An operation whose baselines are the AgentTel SDK's (their plain names, no computed_ ones)."""
    now = datetime.now(timezone.utc)
    await storage.save_service(Service(name=SERVICE, tier=tier, first_seen=now - timedelta(days=30), last_seen=now))
    await storage.save_operation(Operation(name=OPERATION, service_name=SERVICE, last_seen=now))
    await storage.record_metrics(SERVICE, OPERATION, {
        "error_rate": error_rate, "baseline_error_rate": error_rate, "latency_p99_ms": p99,
        "baseline_latency_p99_ms": p99, "throughput_rpm": 600.0,
    })


class _Later(datetime):
    """The SLO agent's clock, ``offset`` ahead: time passes for the agent, and no data arrive."""

    offset = timedelta(0)

    @classmethod
    def now(cls, tz=None):
        return datetime.now(tz) + cls.offset


def _hours_pass(monkeypatch, hours: float) -> None:
    _Later.offset = timedelta(hours=hours, minutes=1)
    monkeypatch.setattr(slo_agent_module, "datetime", _Later)


async def _cycle(agent) -> None:
    agent._last_fingerprint_by_tenant.clear()  # reason again, as a cycle with new metrics does
    await agent.run_cycle()


async def _card(slo_type: SloType = SloType.AVAILABILITY) -> SloProposal:
    [card] = [
        p for status in ("pending", "snoozed") for p in await storage.list_slo_proposals(status)
        if p.slo_type == slo_type
    ]
    return card


async def _models_card(agent, monkeypatch, memory_telemetry_store, *proposals: dict, **operation) -> SloProposal:
    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda *_a, **_k: _Model(*proposals))
    await _sdk_operation(**operation)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=2_000, at=_ago(minutes=30))
    await _cycle(agent)
    return await _card()


@pytest.mark.parametrize(("models", "made"), [
    (0.9995, 0.999),  # over the standard tier's 99.9%: made at it (test_slo_proposal_baseline_bound.py)
    (0.998, 0.998),  # within it: the model's own
])
async def test_a_models_target_stands_while_nothing_new_comes(
    heuristic_slo_agent, memory_telemetry_store, monkeypatch, models, made,
):
    card = await _models_card(heuristic_slo_agent, monkeypatch, memory_telemetry_store, _models_availability(models))
    assert (card.proposed_target, card.agent_target) == (made, 0.999)  # the agent's own: the tier's ceiling
    assert card.reasoning.startswith(MODEL_SAID)

    for hours in (1, 2, 25):  # hourly on its first day, then daily
        _hours_pass(monkeypatch, hours)
        await _cycle(heuristic_slo_agent)
        card = await _card()
        assert card.rechecked_at > datetime.now(timezone.utc) + timedelta(hours=hours)  # re-checked at this hour
        assert (card.proposed_target, card.previous_target, card.agent_target) == (made, None, 0.999)
        assert card.reasoning.startswith(MODEL_SAID)
        assert card.status == "pending"


async def test_once_the_data_move_the_agents_own_target_takes_its_place(
    heuristic_slo_agent, memory_telemetry_store, monkeypatch,
):
    await _models_card(heuristic_slo_agent, monkeypatch, memory_telemetry_store, _models_availability(0.9995))

    # The SDK's baseline moves: 0.4% of requests fail as normal, not 0.02%.
    await storage.record_metrics(SERVICE, OPERATION, {"error_rate": 0.004, "baseline_error_rate": 0.004})
    _hours_pass(monkeypatch, 1)
    await _cycle(heuristic_slo_agent)

    card = await _card()
    own = heuristic_availability_target(0.004, 0.004, 0.0, "standard")[0]
    assert own == 0.992  # half the budget left at 0.4%
    assert (card.proposed_target, card.previous_target, card.agent_target) == (own, 0.999, None)
    assert card.reasoning.startswith("Availability SLO based on normal error rate 0.40%")
    assert MODEL_SAID not in card.reasoning

    # From here it's the agent's card: a day on, nothing new, nothing moves and nothing is noted.
    _hours_pass(monkeypatch, 26)
    await _cycle(heuristic_slo_agent)
    later = await _card()
    assert (later.proposed_target, later.previous_target, later.agent_target) == (own, None, None)


async def test_the_agents_own_card_has_no_agent_target_and_is_rechecked_as_before(
    heuristic_slo_agent, memory_telemetry_store, monkeypatch,
):
    await _sdk_operation()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=2_000, at=_ago(minutes=30))
    await _cycle(heuristic_slo_agent)
    card = await _card()
    assert (card.proposed_target, card.agent_target) == (0.999, None)

    await storage.record_metrics(SERVICE, OPERATION, {"error_rate": 0.004, "baseline_error_rate": 0.004})
    _hours_pass(monkeypatch, 1)
    await _cycle(heuristic_slo_agent)
    after = await _card()
    assert after.proposed_target == heuristic_availability_target(0.004, 0.004, 0.0, "standard")[0]
    assert (after.previous_target, after.agent_target) == (0.999, None)
    assert after.reasoning.startswith("Availability SLO based on normal error rate 0.40%")

    # What a re-check sets on such a card is what it set before agent_target: no new field.
    fresh = {"target": 0.9956, "baseline": 0.996, "headroom_pct": 0.04, "reasoning": "Evidence."}
    update = recheck_update(after, fresh, [], 48.0, False, datetime.now(timezone.utc))
    assert "agent_target" not in update
    assert update["proposed_target"] == 0.9956


async def test_a_target_a_person_set_on_a_models_card_is_kept(
    client, heuristic_slo_agent, memory_telemetry_store, monkeypatch,
):
    card = await _models_card(heuristic_slo_agent, monkeypatch, memory_telemetry_store, _models_availability(0.998))
    assert card.agent_target == 0.999
    resp = await client.patch(f"/api/slos/proposals/{card.id}", json={"proposed_target": 0.997})
    assert resp.json()["data"]["target_edited"] is True

    # The data move, and a day passes: the person's target stays, whatever the agent's own says.
    await storage.record_metrics(SERVICE, OPERATION, {"error_rate": 0.004, "baseline_error_rate": 0.004})
    _hours_pass(monkeypatch, 25)
    await _cycle(heuristic_slo_agent)

    stored = await _card()
    assert stored.rechecked_at is not None
    assert (stored.proposed_target, stored.previous_target, stored.target_edited) == (0.997, None, True)
    assert stored.reasoning == MODEL_SAID  # a person's target gets no note of what it leaves


async def test_a_models_latency_threshold_stands_until_the_agents_own_moves(
    heuristic_slo_agent, memory_telemetry_store, monkeypatch,
):
    """The SDK states a 100 ms p99: the agent's own threshold is 110 ms, the model's 150 ms. Re-checked
    daily, the model's stands; once the stated p99 is 200 ms the agent's own is 220 ms, lowered to the
    cap at twice the 100 ms the operation's hours show, and 200 ms takes its place."""
    monkeypatch.setattr(
        slo_agent_module, "get_provider_for_scope",
        lambda *_a, **_k: _Model(_models_availability(0.998), _models_latency(150.0)),
    )
    await _sdk_operation()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=2_000, at=_ago(minutes=30))
    await _cycle(heuristic_slo_agent)
    card = await _card(SloType.LATENCY)
    own = heuristic_latency_target(100.0, 100.0, 0.0, "standard")[0]
    assert own == 110.0
    assert (card.proposed_target, card.agent_target) == (150.0, own)

    _hours_pass(monkeypatch, 1)  # latency is re-checked daily
    await _cycle(heuristic_slo_agent)
    assert (await _card(SloType.LATENCY)).rechecked_at is None

    _hours_pass(monkeypatch, 25)
    await _cycle(heuristic_slo_agent)
    held = await _card(SloType.LATENCY)
    assert held.rechecked_at is not None
    assert (held.proposed_target, held.previous_target, held.agent_target) == (150.0, None, own)
    assert held.reasoning.startswith(MODEL_SAID)

    await storage.record_metrics(SERVICE, OPERATION, {"latency_p99_ms": 200.0, "baseline_latency_p99_ms": 200.0})
    _hours_pass(monkeypatch, 50)
    await _cycle(heuristic_slo_agent)
    moved = await _card(SloType.LATENCY)
    assert heuristic_latency_target(200.0, 200.0, 0.0, "standard")[0] == 220.0
    assert (moved.proposed_target, moved.previous_target, moved.agent_target) == (200.0, 150.0, None)
    assert MODEL_SAID not in moved.reasoning


@pytest.mark.parametrize("back", ["snooze ends", "restored"])
@pytest.mark.parametrize("data_move", [False, True])
async def test_a_models_card_back_from_a_snooze_or_restored_follows_the_same_rule(
    client, heuristic_slo_agent, memory_telemetry_store, monkeypatch, back, data_move,
):
    card = await _models_card(heuristic_slo_agent, monkeypatch, memory_telemetry_store, _models_availability(0.998))
    assert (await client.post(f"/api/slos/proposals/{card.id}/snooze", json={})).status_code == 200
    if back == "restored":
        assert (await client.post(f"/api/slos/proposals/{card.id}/restore")).status_code == 200
    else:
        snoozed = await storage.get_slo_proposal(card.id)
        snoozed.snoozed_until = _ago(minutes=1)
        await storage.save_slo_proposal(snoozed)
    if data_move:
        await storage.record_metrics(SERVICE, OPERATION, {"error_rate": 0.004, "baseline_error_rate": 0.004})

    await _cycle(heuristic_slo_agent)

    stored = await storage.get_slo_proposal(card.id)
    assert stored.status == "pending" and stored.rechecked_at is not None
    assert stored.decided_by == ("agent" if back == "snooze ends" else "admin")
    if data_move:
        own = heuristic_availability_target(0.004, 0.004, 0.0, "standard")[0]
        assert (stored.proposed_target, stored.previous_target, stored.agent_target) == (own, 0.998, None)
    else:
        assert (stored.proposed_target, stored.previous_target, stored.agent_target) == (0.998, None, 0.999)
        assert stored.reasoning.startswith(MODEL_SAID)


def test_the_hold_reads_the_agents_own_target_not_the_cards():
    """A model's 99.5% made where the agent's own was 99.9%: today's 99.9% is no move, so the card keeps
    99.5%, though 99.9% is far from it. Today's 99.5% is a move from 99.9%, though it is the card's own."""
    now = datetime.now(timezone.utc)
    card = _proposal(SloType.AVAILABILITY, 0.995, agent_target=0.999)
    kept = recheck_update(card, {"target": 0.999, "baseline": 0.9998, "headroom_pct": 0.1, "reasoning": "Own."}, [], 48.0, False, now)
    assert "proposed_target" not in kept and kept["previous_target"] is None and kept["reasoning"] == "r"
    moved = recheck_update(card, {"target": 0.995, "baseline": 0.996, "headroom_pct": 0.1, "reasoning": "Own."}, [], 48.0, False, now)
    assert (moved["proposed_target"], moved["previous_target"], moved["agent_target"]) == (0.995, None, None)
    assert moved["reasoning"] == "Own."


# --- a held card: what it says, what it's held to, and what carries agent_target ----------------------


async def test_a_held_availability_card_says_what_its_target_leaves_today(
    heuristic_slo_agent, memory_telemetry_store, monkeypatch,
):
    """A card says what its availability target leaves of the budget on real requests. A held card keeps
    the model's target, so it says what that target leaves today, as the agent's own card says what its
    own leaves: not the figure from when it was made, and not nothing. Its headroom is the held target's
    from today's normal, not the agent's own target's."""
    card = await _models_card(heuristic_slo_agent, monkeypatch, memory_telemetry_store, _models_availability(0.998))
    assert card.reasoning.startswith(f"{MODEL_SAID} 99.8% leaves 100% of the budget over less than 1 hour")

    for hours, span in ((1, "the last 1 hour"), (25, "the last 25 hours")):
        _hours_pass(monkeypatch, hours)
        await _cycle(heuristic_slo_agent)
        held = await _card()
        assert (held.proposed_target, held.agent_target) == (0.998, 0.999)
        assert held.reasoning.startswith(f"{MODEL_SAID} 99.8% leaves 100% of the budget over {span}")
        assert held.reasoning.count("of the budget") == 1
        assert held.headroom_pct == headroom_pct(SloType.AVAILABILITY, 0.9998, 0.998)  # 0.2, not 0.999's 0.1


async def test_a_models_latency_threshold_is_held_where_the_floor_raised_the_agents_own(
    heuristic_slo_agent, memory_telemetry_store, monkeypatch,
):
    """5% of requests take 130 ms: the threshold floor raises the agent's own 110 ms to leave half the
    budget, and agent_target is that raised one, as the re-check works its own out. The model's 150 ms
    stands at the daily re-check: nothing in the data moved."""
    monkeypatch.setattr(
        slo_agent_module, "get_provider_for_scope",
        lambda *_a, **_k: _Model(_models_availability(0.998), _models_latency(150.0)),
    )
    await _sdk_operation()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1_900, at=_ago(minutes=30))
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=100, latency_ms=130.0, at=_ago(minutes=30))
    await _cycle(heuristic_slo_agent)
    card = await _card(SloType.LATENCY)
    assert card.proposed_target == 150.0
    assert card.agent_target is not None and card.agent_target > 110.0  # raised by the floor, not the bare 110 ms

    _hours_pass(monkeypatch, 25)
    await _cycle(heuristic_slo_agent)
    held = await _card(SloType.LATENCY)
    assert held.rechecked_at is not None
    assert (held.proposed_target, held.previous_target, held.agent_target) == (150.0, None, card.agent_target)
    assert held.reasoning.startswith(MODEL_SAID)


@pytest.mark.parametrize("by_model", [False, True])
async def test_only_a_models_card_carries_agent_target_in_its_action(
    client, heuristic_slo_agent, memory_telemetry_store, monkeypatch, by_model,
):
    """propose_slo's params, which its audit row keeps, are what they were for the agent's own card;
    a card the model made carries agent_target beside them, for the handler to save."""
    if by_model:
        monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda *_a, **_k: _Model(_models_availability(0.998)))
    await _sdk_operation()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=2_000, at=_ago(minutes=30))
    await _cycle(heuristic_slo_agent)

    rows = (await client.get("/api/audit", params={"limit": 50})).json()["data"]
    rows = rows.get("entries", rows) if isinstance(rows, dict) else rows
    proposed = [r.get("input_data") or {} for r in rows if r.get("action_type") == "propose_slo"]
    [availability] = [params for params in proposed if params.get("slo_type") == "availability"]
    if by_model:
        assert availability["agent_target"] == 0.999
    else:
        assert "agent_target" not in availability
    assert "worded_by" not in availability  # kept on the card and the action, not in its params
    [card] = [p for p in await storage.list_slo_proposals("pending") if p.slo_type == SloType.AVAILABILITY]
    assert card.worded_by is (WordedBy.MODEL if by_model else WordedBy.RULES)


async def test_a_card_whose_llm_call_failed_says_the_rules_wrote_it(
    heuristic_slo_agent, memory_telemetry_store, monkeypatch,
):
    """The model is asked and its call fails: the card is the agent's own, and says so."""
    class Failing:
        async def analyze(self, *_a, **_k):
            raise RuntimeError("the call failed")

    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda *_a, **_k: Failing())
    await _sdk_operation()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=2_000, at=_ago(minutes=30))
    await _cycle(heuristic_slo_agent)
    [card] = [p for p in await storage.list_slo_proposals("pending") if p.slo_type == SloType.AVAILABILITY]
    assert (card.worded_by, card.agent_target) == (WordedBy.RULES, None)
    assert MODEL_SAID not in card.reasoning


# --- a target a new card's rules would change isn't held: the data moved --------------------------------


async def test_a_models_threshold_the_floor_would_raise_is_not_held(
    heuristic_slo_agent, memory_telemetry_store, monkeypatch,
):
    """The model's 105 ms stands when the card is made: its requests take 100 ms. Then 100 of them take
    108 ms, and leaving half the budget takes 109 ms. The agent's own 110 ms doesn't move, but the
    model's 105 ms no longer stands under the floor every threshold is held to, new or re-checked: the
    data moved, and the card takes the agent's own."""
    monkeypatch.setattr(
        slo_agent_module, "get_provider_for_scope",
        lambda *_a, **_k: _Model(_models_availability(0.998), _models_latency(105.0)),
    )
    await _sdk_operation()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=2_000, at=_ago(minutes=30))
    await _cycle(heuristic_slo_agent)
    card = await _card(SloType.LATENCY)
    assert (card.proposed_target, card.agent_target) == (105.0, 110.0)
    assert card.worded_by is WordedBy.MODEL

    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=100, latency_ms=108.0, at=_ago(minutes=20))
    _hours_pass(monkeypatch, 25)
    await _cycle(heuristic_slo_agent)

    moved = await _card(SloType.LATENCY)
    assert moved.rechecked_at is not None
    assert not target_moved(SloType.LATENCY, 105.0, 110.0)  # under 5%: no previous target, as for any card
    assert (moved.proposed_target, moved.previous_target, moved.agent_target) == (110.0, None, None)
    assert MODEL_SAID not in moved.reasoning
    assert moved.worded_by is WordedBy.RULES  # its words are the rules' again


async def test_a_models_availability_target_over_todays_bound_is_not_held(
    heuristic_slo_agent, memory_telemetry_store, monkeypatch,
):
    """0.4% failing as normal: the model's 99.6% comes down to the bound, 99.2%, which leaves half the
    budget, as the agent's own does. The rate rises to 0.41%: the agent's own moves to 99.18%, less than
    5% of its budget, but the card's 99.2% is now over the bound, which a new card never allows. The card
    takes the agent's own."""
    card = await _models_card(
        heuristic_slo_agent, monkeypatch, memory_telemetry_store, _models_availability(0.996), error_rate=0.004,
    )
    made_own = heuristic_availability_target(0.004, 0.004, 0.0, "standard")[0]
    assert (card.proposed_target, card.agent_target) == (0.992, made_own) == (0.992, 0.992)
    assert card.reasoning.startswith(MODEL_SAID)

    await storage.record_metrics(SERVICE, OPERATION, {"error_rate": 0.0041, "baseline_error_rate": 0.0041})
    _hours_pass(monkeypatch, 1)
    await _cycle(heuristic_slo_agent)

    own = heuristic_availability_target(0.0041, 0.0041, 0.0, "standard")[0]
    assert own == 0.9918
    assert not target_moved(SloType.AVAILABILITY, made_own, own)  # the agent's own alone wouldn't release it
    moved = await _card()
    assert (moved.proposed_target, moved.previous_target, moved.agent_target) == (own, None, None)
    assert MODEL_SAID not in moved.reasoning


@pytest.mark.parametrize(("entry", "target", "stands"), [
    ({"baseline_error_rate": 0.0002}, 0.999, True),  # at the standard tier's ceiling, under the normal
    ({"baseline_error_rate": 0.0042}, 0.996, False),  # over the normal of 99.58%
    ({"baseline_error_rate": 0.003}, 0.995, False),  # over 99.4%, which leaves half the budget at 0.3%
    ({"baseline_error_rate": 0.003}, 0.994, True),
    ({"baseline_error_rate": 0.003}, 0.991, True),  # at the floor: 99.1% allows 3 x 0.3%
    ({"baseline_error_rate": 0.003}, 0.9909, False),  # under it
    ({"sli_requests": 10_000, "sli_errors": 0}, 0.99, False),  # under the standard tier's 99.5%, the floor here
    ({"sli_requests": 10_000, "sli_errors": 0}, 0.999, True),  # a sample that supports more, on the steps
    ({"sli_requests": 10_000, "sli_errors": 20}, 0.998, False),  # a sample that now supports less
    ({"sli_requests": 10_000, "sli_errors": 0}, 0.9871, False),  # off the agent's steps
])
def test_a_models_availability_target_stands_while_a_new_cards_rules_let_it(entry, target, stands):
    proposal = _proposal(SloType.AVAILABILITY, target, agent_target=0.999)
    entry = {"service": "s", "operation": "o", "tier": "standard", **entry}
    assert _still_stands(proposal, entry, {}, None, [], datetime.now(timezone.utc)) is stands


@pytest.mark.parametrize(("target", "stands"), [(150.0, True), (250.0, False)])
def test_a_models_threshold_over_the_cap_doesnt_stand(target, stands):
    """Twice the normal p99 of 100 ms caps every threshold: 250 ms would come down to 200 ms."""
    proposal = _proposal(SloType.LATENCY, target, agent_target=110.0)
    entry = {"service": "s", "operation": "o", "baseline_latency_p99_ms": 100.0}
    assert _still_stands(proposal, entry, {"baseline": 100.0}, None, [], datetime.now(timezone.utc)) is stands


# --- the hold, beside the target that leaves half the budget ------------------------------------------------


async def test_a_models_target_is_held_beside_the_target_that_leaves_half_the_budget(
    heuristic_slo_agent, memory_telemetry_store, monkeypatch,
):
    """0.3% failing as normal: the agent's own is 99.4%, which leaves half the budget, and that is
    agent_target. The model's 99.2%, between the floor and the bound, is held while nothing moves:
    hourly on the card's first day, then daily."""
    card = await _models_card(
        heuristic_slo_agent, monkeypatch, memory_telemetry_store, _models_availability(0.992), error_rate=0.003,
    )
    assert (card.proposed_target, card.agent_target) == (0.992, 0.994)

    for hours in (1, 2, 25):
        _hours_pass(monkeypatch, hours)
        await _cycle(heuristic_slo_agent)
        held = await _card()
        assert held.rechecked_at > datetime.now(timezone.utc) + timedelta(hours=hours)
        assert (held.proposed_target, held.previous_target, held.agent_target) == (0.992, None, 0.994)
        assert held.reasoning.startswith(MODEL_SAID)


@pytest.mark.parametrize(("moved_to", "own", "held"), [
    (0.00305, 0.9939, True),  # a 0.61% budget against 0.6%: under 5%
    (0.0035, 0.993, False),  # a 0.7% budget against 0.6%: over 5%
])
async def test_the_hold_lets_go_once_the_agents_own_moves_over_five_percent(
    heuristic_slo_agent, memory_telemetry_store, monkeypatch, moved_to, own, held,
):
    await _models_card(
        heuristic_slo_agent, monkeypatch, memory_telemetry_store, _models_availability(0.992), error_rate=0.003,
    )
    await storage.record_metrics(SERVICE, OPERATION, {"error_rate": moved_to, "baseline_error_rate": moved_to})
    _hours_pass(monkeypatch, 1)
    await _cycle(heuristic_slo_agent)

    assert heuristic_availability_target(moved_to, moved_to, 0.0, "standard")[0] == own
    assert target_moved(SloType.AVAILABILITY, 0.994, own) is not held
    after = await _card()
    if held:
        assert (after.proposed_target, after.previous_target, after.agent_target) == (0.992, None, 0.994)
        assert after.reasoning.startswith(MODEL_SAID)
    else:
        assert (after.proposed_target, after.previous_target, after.agent_target) == (own, 0.992, None)
        assert MODEL_SAID not in after.reasoning


async def test_a_held_target_under_todays_floor_gives_way(heuristic_slo_agent, memory_telemetry_store, monkeypatch):
    """The model's 99.1% stands at 0.3%: it allows 3 times the rate, the floor here, under the standard
    tier's 99.5%. The rate falls to 0.29%: the agent's own moves from 99.4% to 99.42%, less than 5% of its
    budget, but 3 times the rate is now allowed by 99.13%, over the card's 99.1%, which a new card's floor
    no longer lets stand. The card takes the agent's own."""
    card = await _models_card(
        heuristic_slo_agent, monkeypatch, memory_telemetry_store, _models_availability(0.991), error_rate=0.003,
    )
    assert (card.proposed_target, card.agent_target) == (0.991, 0.994)

    await storage.record_metrics(SERVICE, OPERATION, {"error_rate": 0.0029, "baseline_error_rate": 0.0029})
    _hours_pass(monkeypatch, 1)
    await _cycle(heuristic_slo_agent)

    own = heuristic_availability_target(0.0029, 0.0029, 0.0, "standard")[0]
    assert own == 0.9942 and not target_moved(SloType.AVAILABILITY, 0.994, own)
    moved = await _card()
    assert (moved.proposed_target, moved.previous_target, moved.agent_target) == (own, 0.991, None)
    assert MODEL_SAID not in moved.reasoning


# --- an operation that now fails 10% or more --------------------------------------------------------
#
# Today's metrics give it no availability target (a normal rate of 10% or more gets none), so there is
# nothing new to propose. The card keeps its target, and its evidence is refreshed on the usual
# timetable all the same: the share, the risk and the note say how bad it is now.

FAILED, OF = 1_209, 6_470  # 18.7% failing: 81.3% good
MADE_ON = "Availability SLO based on 255 requests so far. 90% leaves 53% of the budget over less than 1 hour."


async def failing_card(store, *, made: timedelta = timedelta(hours=1, minutes=1), baseline: float | None = None, **fields) -> SloProposal:
    """A card at 90% made ``made`` ago on 12 failed of 255; since then the operation has served 6,470
    requests in all, 1,209 of them failed. ``baseline``: the operation's normal error rate, if it has one."""
    now = datetime.now(timezone.utc)
    await storage.save_service(Service(name=SERVICE, tier="standard", first_seen=now - made, last_seen=now))
    await storage.save_operation(Operation(name=OPERATION, service_name=SERVICE, last_seen=now))
    metrics = {"error_rate": FAILED / OF, "latency_p99_ms": 100.0, "throughput_rpm": 100.0}
    if baseline is not None:
        metrics["baseline_error_rate"] = baseline
    await storage.record_metrics(SERVICE, OPERATION, metrics)
    await write_traffic(store, SERVICE, OPERATION, requests=255, errors=12, at=now - made + timedelta(minutes=1))
    await write_traffic(store, SERVICE, OPERATION, requests=OF - 255, errors=FAILED - 12, at=now - timedelta(minutes=2))
    card = SloProposal(**{
        "id": str(ULID()), "agent_id": "slo-agent", "service_name": SERVICE, "operation_name": OPERATION,
        "slo_type": SloType.AVAILABILITY, "proposed_target": 0.9, "reasoning": MADE_ON,
        "observed_baseline": 0.953, "headroom_pct": 5.6, "created_at": now - made, "provisional": True,
        "data_hours": made.total_seconds() / 3600, "observed_share": 0.9529, "observed_share_days": 14,
        "observed_share_from": (now - made).isoformat(), "risk": ProposalRisk.ROOMY, **fields,
    })
    await storage.save_slo_proposal(card)
    return card


async def test_a_card_whose_operation_now_fails_a_lot_is_still_rechecked_hourly(
    heuristic_slo_agent, memory_telemetry_store, monkeypatch,
):
    made = await failing_card(memory_telemetry_store, previous_target=0.95)

    await _cycle(heuristic_slo_agent)
    card = await storage.get_slo_proposal(made.id)
    assert card.rechecked_at is not None
    assert card.observed_share == pytest.approx(1 - FAILED / OF, abs=1e-4)  # 81.3%
    assert card.risk == ProposalRisk.RISKY
    assert (card.proposed_target, card.previous_target, card.status) == (0.9, None, "pending")
    assert card.observed_baseline == pytest.approx(1 - FAILED / OF, abs=1e-6)  # where it is now: no normal yet
    assert card.headroom_pct == headroom_pct(SloType.AVAILABILITY, card.observed_baseline, 0.9)
    assert "90% leaves 0% of the budget over the last " in card.reasoning
    assert card.reasoning.endswith("so staying at that rate would turn the zone red.")
    assert "53% of the budget" not in card.reasoning  # the first minutes' evidence is gone
    assert card.data_hours < 3

    # The next cycle has nothing to do; an hour later it's checked again.
    await _cycle(heuristic_slo_agent)
    assert (await storage.get_slo_proposal(made.id)).rechecked_at == card.rechecked_at
    _hours_pass(monkeypatch, 1)
    await _cycle(heuristic_slo_agent)
    assert (await storage.get_slo_proposal(made.id)).rechecked_at > card.rechecked_at


async def test_a_card_whose_operation_fails_a_lot_as_normal_is_rechecked_daily(
    heuristic_slo_agent, memory_telemetry_store, monkeypatch,
):
    made = await failing_card(memory_telemetry_store, made=timedelta(hours=26), baseline=FAILED / OF)

    await _cycle(heuristic_slo_agent)
    card = await storage.get_slo_proposal(made.id)
    assert card.rechecked_at is not None
    assert (card.proposed_target, card.risk, card.provisional) == (0.9, ProposalRisk.RISKY, False)
    assert card.observed_share == pytest.approx(1 - FAILED / OF, abs=1e-4)
    assert card.data_hours > 24

    _hours_pass(monkeypatch, 2)
    await _cycle(heuristic_slo_agent)
    assert (await storage.get_slo_proposal(made.id)).rechecked_at == card.rechecked_at  # daily, past a day of data
    _hours_pass(monkeypatch, 25)
    await _cycle(heuristic_slo_agent)
    assert (await storage.get_slo_proposal(made.id)).rechecked_at > card.rechecked_at


async def test_a_target_a_person_set_on_a_failing_operations_card_is_kept(heuristic_slo_agent, memory_telemetry_store):
    made = await failing_card(
        memory_telemetry_store, made=timedelta(hours=26), baseline=FAILED / OF, proposed_target=0.95, target_edited=True,
    )

    await _cycle(heuristic_slo_agent)
    card = await storage.get_slo_proposal(made.id)
    assert card.rechecked_at is not None
    assert (card.proposed_target, card.target_edited, card.risk) == (0.95, True, ProposalRisk.RISKY)
    assert card.observed_share == pytest.approx(1 - FAILED / OF, abs=1e-4)


async def test_a_failing_operation_with_no_counts_is_looked_for_hourly_not_every_cycle(
    heuristic_slo_agent, memory_telemetry_store, monkeypatch,
):
    """Today's metrics have it failing, but the store has no requests for it: nothing changes on the
    card, and the store is asked again an hour later, not every 30 seconds."""
    made = await failing_card(memory_telemetry_store, made=timedelta(hours=26), baseline=FAILED / OF)
    entry = {
        "service": SERVICE, "operation": OPERATION, "error_rate": FAILED / OF, "baseline_error_rate": FAILED / OF,
        "latency_p99_ms": 100.0, "baseline_latency_p99_ms": 100.0,
    }
    seen: list[list[str | None]] = []

    async def no_counts(keys):
        if wanted := [key.operation_name for key in keys]:  # with no keys, nothing is read
            seen.append(wanted)
        return {}

    monkeypatch.setattr(heuristic_slo_agent, "_baseline_counts", no_counts)

    for _ in range(3):
        assert await heuristic_slo_agent._decide_rechecks([entry]) == []
    assert seen == [[OPERATION]]
    stored = await storage.get_slo_proposal(made.id)
    assert (stored.rechecked_at, stored.observed_share, stored.risk) == (None, made.observed_share, made.risk)  # nothing changed

    looked = heuristic_slo_agent._no_counts_looked_at[get_tenant_id()]
    looked[made.id] -= timedelta(minutes=61)
    assert await heuristic_slo_agent._decide_rechecks([entry]) == []
    assert seen == [[OPERATION], [OPERATION]]


async def test_once_the_rate_falls_under_ten_percent_the_usual_recheck_takes_over(
    heuristic_slo_agent, memory_telemetry_store, monkeypatch,
):
    made = await failing_card(memory_telemetry_store)
    await _cycle(heuristic_slo_agent)
    failing = await storage.get_slo_proposal(made.id)
    assert (failing.proposed_target, failing.risk) == (0.9, ProposalRisk.RISKY)
    assert failing.rechecked_at is not None

    await storage.record_metrics(SERVICE, OPERATION, {"error_rate": 0.001, "baseline_error_rate": 0.001})
    _hours_pass(monkeypatch, 1)
    await _cycle(heuristic_slo_agent)

    card = await storage.get_slo_proposal(made.id)
    own = heuristic_availability_target(0.001, 0.001, 0.0, "standard")[0]
    assert (card.proposed_target, card.previous_target) == (own, 0.9)
    assert card.reasoning.startswith("Availability SLO based on normal error rate 0.10%")
    assert card.rechecked_at > failing.rechecked_at
