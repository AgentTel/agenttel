"""Every latency proposal goes through one cap, whoever wrote its target.

    an LLM's target ───┐
    the heuristics' ───┴──▶ with_threshold_floor: over twice the normal p99, down to it
        ├─ nothing past it to leave half the budget ──▶ offered there: "Lowered from ... twice the normal p99."
        └─ leaves nothing even there ─────────────────▶ not offered, and why (skip_slo_proposal)

The heuristics start from the operation's last week, the cap from the median of 14 days of hourly
p99s, or that week if it's lower. A slowdown filling most of the week moves the first and not the
second. Only an LLM's target was held to the cap: the heuristics' went past it on a first look, on
the look again at a skip an hour on, and on the daily re-check of a card. On a new operation's first
day they start from the SLI so far, so a slow first hour did the same.

A lowered target states the cap's normal as its baseline, the p99 its reasoning names, and its
headroom is from that, whatever baseline it came with: after a slow week the heuristics' is over the
cap, and an LLM states its own. A card a person edits states the same p99 as the agent's card, at the
edit and on its re-checks. A warning on a saved latency SLO suggests no threshold over the cap either.
"""

from __future__ import annotations

import pytest
from ulid import ULID

from agenttel_server.agents.slo import agent as slo_agent_module
from agenttel_server.data.storage import storage
from agenttel_server.models.audit import AuditQuery
from agenttel_server.models.slo import ProposalRisk, SloProposal, SloType
from agenttel_server.models.telemetry_store import OperationKey
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.slo.proposals import headroom_pct
from agenttel_server.platform.slo.reads import baseline_histories
from agenttel_server.platform.telemetry.sketch_aggregator import SketchAggregator
from tests.sli_traffic import OPERATION, SERVICE, save_slo, seed_operation
from tests.test_slo_entry_rule_readers import _analysis, _hourly
from tests.test_slo_proposal_per_type import _AVAILABILITY, _ago, _cycles, _pending_types, _says

# What leaving nothing at the cap says, on any path: the skip's reason, and a pending card's reasoning. The
# traffic begins 335 h 30 min ago: "the last 13 days", rounded down as the card's Data row is.
LEAVES_NOTHING = "35.8% of requests over the last 13 days take about 800 ms, so 200 ms leaves 0% of the budget."
_LLM_LATENCY = {
    "service": SERVICE, "operation": OPERATION, "type": "latency", "target": 1074.0, "baseline": 800.0, "headroom_pct": 34.5,
    "reasoning": "From the LLM",
}


async def _slow_last_five_days(store, slow_ms: float = 800.0, slow_share: float = 1.0) -> None:
    """9 days at 100 ms, then 5 with ``slow_share`` of each hour's 1,000 requests at ``slow_ms``: the
    week the heuristics start from reads a p99 of ``slow_ms``, the 14 days the cap reads 100 ms."""
    await seed_operation(history=False)
    slow = [("SERVER", 1000.0 * slow_share, False, slow_ms)]
    await _hourly(store, slow + ([("SERVER", 1000.0 * (1 - slow_share), False, 100.0)] if slow_share < 1 else []), hours=120)
    await _hourly(store, [("SERVER", 1000.0, False, 100.0)], hours=215, first=121)


async def _metrics(p99: float) -> None:
    """The current p99 and the server's baselines, as the sketch pipeline writes them."""
    await storage.record_metrics(SERVICE, OPERATION, {"computed_latency_p99_ms": p99})
    await SketchAggregator()._write_all_baselines({(get_tenant_id(), SERVICE, OPERATION)})


async def _skips() -> list[str]:
    rows = (await storage.query_audit_entries(AuditQuery(action_types=("skip_slo_proposal",)), limit=20)).entries
    return [row.description for row in rows]


@pytest.mark.parametrize("llm", [False, True], ids=["heuristics", "LLM"])
async def test_a_target_past_the_cap_that_leaves_nothing_there_isnt_offered_whoever_wrote_it(
    llm, heuristic_slo_agent, memory_telemetry_store, monkeypatch,
):
    """The heuristics proposed 1,074 ms off the week's 800 ms, past the 200 ms cap an LLM's 1,074 ms
    came down to. Both are 200 ms now, which leaves nothing, so neither is offered, for one reason."""
    if llm:
        model = _says(_LLM_LATENCY)
        monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda *_a, **_k: model)
    await _slow_last_five_days(memory_telemetry_store)

    analysis = await _analysis(heuristic_slo_agent, {"computed_latency_p99_ms": 800.0})

    assert [p for p in analysis["proposals"] if p["type"] == "latency"] == []
    assert analysis["skipped_proposals"] == [{
        "service": SERVICE, "operation": OPERATION, "target": 200.0, "slo_type": "latency",
        "reason": f"{LEAVES_NOTHING} It'll be looked at again as those requests leave the last 14 days.",
    }]


async def test_a_skip_holds_when_the_heuristics_look_again(heuristic_slo_agent, memory_telemetry_store, monkeypatch):
    """An LLM's target came down to the cap and left nothing, so none was offered. The look an hour
    on is the heuristics' alone, and theirs, past the cap, was offered."""
    model = _says(_AVAILABILITY, _LLM_LATENCY)
    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda *_a, **_k: model)
    await _slow_last_five_days(memory_telemetry_store)
    await _metrics(800.0)

    await _cycles(heuristic_slo_agent, 1)
    assert await _pending_types() == {"availability"}
    assert await _skips() == [f"No latency SLO proposed for {OPERATION} on {SERVICE}: {LEAVES_NOTHING} It'll be looked at again as those requests leave the last 14 days."]

    await _cycles(heuristic_slo_agent, 1)  # the skip's look again, the heuristics', is due at once

    # It looked again, and the heuristics' target came down to the cap and was skipped there.
    assert heuristic_slo_agent._last_analysis_by_tenant[get_tenant_id()]["skipped_proposals"] == [{
        "service": SERVICE, "operation": OPERATION, "target": 200.0, "slo_type": "latency",
        "reason": f"{LEAVES_NOTHING} It'll be looked at again as those requests leave the last 14 days.",
    }]
    assert await _pending_types() == {"availability"}
    assert len(await _skips()) == 1  # said once a week


async def test_the_daily_recheck_holds_a_waiting_card_to_the_cap(heuristic_slo_agent, memory_telemetry_store):
    """Today's target for a card is the heuristics': it moved to 1,074 ms and read roomy. It stays
    waiting at the cap, risky, saying what that leaves, as one a raise takes there does."""
    await _slow_last_five_days(memory_telemetry_store)
    await _metrics(800.0)
    card = SloProposal(
        id=str(ULID()), agent_id="slo-agent", service_name=SERVICE, operation_name=OPERATION, slo_type=SloType.LATENCY,
        proposed_target=110.0, reasoning="r", observed_baseline=100.0, headroom_pct=10.0, data_hours=72.0, created_at=_ago(days=4),
    )
    await storage.save_slo_proposal(card)

    await heuristic_slo_agent.run_cycle()

    stored = await storage.get_slo_proposal(card.id)
    assert stored.status == "pending"
    assert (stored.proposed_target, stored.previous_target, stored.risk) == (200.0, 110.0, ProposalRisk.RISKY)
    assert LEAVES_NOTHING in stored.reasoning
    # Its p99 is the cap's normal its reasoning names, not the week's 798 ms, and its headroom is from that.
    assert stored.observed_baseline == pytest.approx(99.8, abs=0.1) and stored.headroom_pct == 100.4


async def test_a_heuristic_card_held_at_the_cap_states_the_caps_normal_as_its_p99(heuristic_slo_agent, memory_telemetry_store):
    """5 days with 1.5% of requests at 800 ms: the week reads a p99 of 798 ms, and the heuristics
    offered 1,074 ms, roomy. 200 ms still leaves some of the budget, so the card is offered there. Its
    baseline is the cap's normal, the p99 its reasoning names, and its headroom is from that. The slow
    week shows in what 200 ms leaves."""
    await _slow_last_five_days(memory_telemetry_store, slow_share=0.015)

    analysis = await _analysis(heuristic_slo_agent, {"computed_latency_p99_ms": 800.0})

    [proposal] = [p for p in analysis["proposals"] if p["type"] == "latency"]
    assert (proposal["target"], proposal["observed_share"], proposal["risk"]) == (200.0, 0.994627, "tight")
    assert proposal["at_cap"] == "0.5% of requests over the last 13 days take about 800 ms, so 200 ms leaves 46% of the budget."
    assert proposal["reasoning"].startswith("Latency SLO based on normal p99 of 100 ms.")
    [action] = heuristic_slo_agent._decide_proposals([proposal], {0})
    assert action.description == (
        f"Propose latency SLO for {OPERATION} on {SERVICE}: 99% of requests under 200 ms (baseline: p99 100 ms, headroom: 100.4%)"
    )


@pytest.mark.parametrize("llm", [False, True], ids=["heuristics", "LLM"])
async def test_a_new_operations_slow_first_hour_gets_no_provisional_latency_card(
    llm, heuristic_slo_agent, memory_telemetry_store, monkeypatch,
):
    """6 hours old, the first of them all at 600 ms. The SLI so far reads a p99 of 602 ms, and the
    heuristics offered 648 ms, provisional, past the 200 ms cap the hours' median p99 gives. There a
    sixth of the requests are slow, which leaves nothing, so neither theirs nor an LLM's is offered."""
    if llm:
        model = _says(_AVAILABILITY, {**_LLM_LATENCY, "target": 648.0, "baseline": 602.0, "headroom_pct": 7.6})
        monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda *_a, **_k: model)
    await seed_operation(history=False)
    await _hourly(memory_telemetry_store, [("SERVER", 1000.0, False, 600.0)], hours=1, first=6)
    await _hourly(memory_telemetry_store, [("SERVER", 1000.0, False, 100.0)], hours=5)

    analysis = await _analysis(heuristic_slo_agent, {"computed_latency_p99_ms": 100.0, "computed_span_count": 6000.0})

    assert [(p["type"], p["provisional"]) for p in analysis["proposals"]] == [("availability", True)]  # its first day
    assert analysis["skipped_proposals"] == [{
        "service": SERVICE, "operation": OPERATION, "target": 200.0, "slo_type": "latency",
        "reason": (
            "16.7% of requests over the last 6 hours take about 600 ms, so 200 ms leaves 0% of the budget. "
            "It'll be looked at again as those requests leave the last 14 days."
        ),
    }]


async def test_a_heuristic_target_past_the_cap_is_offered_there_in_the_words_an_llms_gets(heuristic_slo_agent, memory_telemetry_store):
    """5 days with 1.5% of requests at 190 ms: the week reads a p99 of 190 ms, and the heuristics
    proposed 234 ms. 200 ms counts every one of those requests as good, so that's what's offered."""
    await _slow_last_five_days(memory_telemetry_store, slow_ms=190.0, slow_share=0.015)

    analysis = await _analysis(heuristic_slo_agent, {"computed_latency_p99_ms": 190.0})

    [proposal] = [p for p in analysis["proposals"] if p["type"] == "latency"]
    assert proposal["target"] == 200.0 and "at_cap" not in proposal
    assert proposal["reasoning"] == "Latency SLO based on normal p99 of 100 ms. Lowered from 234 ms to 200 ms, twice the normal p99."
    assert proposal["observed_share"] == 1.0
    assert analysis["skipped_proposals"] == []
    # The baseline it states is the cap's normal its reasoning names, not the week's 191 ms, and its
    # headroom is from that: 200 ms is twice it.
    [action] = heuristic_slo_agent._decide_proposals([proposal], {0})
    assert action.description == (
        f"Propose latency SLO for {OPERATION} on {SERVICE}: 99% of requests under 200 ms (baseline: p99 100 ms, headroom: 100.4%)"
    )


async def test_a_waiting_card_held_to_the_cap_stores_the_caps_normal_as_its_p99(heuristic_slo_agent, memory_telemetry_store):
    """Re-checked on the 190 ms tail, the card comes down to 200 ms and stores the cap's normal as its
    p99, not the week's 191 ms, with its headroom from that, as its description's is."""
    await _slow_last_five_days(memory_telemetry_store, slow_ms=190.0, slow_share=0.015)
    await _metrics(190.0)
    card = SloProposal(
        id=str(ULID()), agent_id="slo-agent", service_name=SERVICE, operation_name=OPERATION, slo_type=SloType.LATENCY,
        proposed_target=110.0, reasoning="r", observed_baseline=100.0, headroom_pct=10.0, data_hours=72.0, created_at=_ago(days=4),
    )
    await storage.save_slo_proposal(card)

    await heuristic_slo_agent.run_cycle()

    stored = await storage.get_slo_proposal(card.id)
    assert stored.proposed_target == 200.0 and stored.observed_baseline < 101.0
    assert stored.headroom_pct == headroom_pct(SloType.LATENCY, stored.observed_baseline, 200.0) == 100.4


async def test_a_lowered_card_drops_the_comparison_its_old_target_had(heuristic_slo_agent, memory_telemetry_store):
    """On the 190 ms tail the heuristics' 234 ms came with an industry comparison of 234 ms. Lowered
    to 200 ms, the card carries none, as a raised one doesn't: the decision step would read it
    beside a target the card no longer has."""
    await _slow_last_five_days(memory_telemetry_store, slow_ms=190.0, slow_share=0.015)

    analysis = await _analysis(heuristic_slo_agent, {"computed_latency_p99_ms": 190.0})

    by_type = {p["type"]: p for p in analysis["proposals"]}
    assert by_type["latency"]["target"] == 200.0 and "industry_comparison" not in by_type["latency"]
    assert by_type["availability"]["industry_comparison"]  # one the cap didn't touch keeps its own


async def test_an_llms_target_the_cap_lowers_states_the_caps_normal_not_its_own(
    heuristic_slo_agent, memory_telemetry_store, monkeypatch,
):
    """On the 190 ms tail an LLM answers 250 ms and states the week's 190 ms as its baseline. Lowered
    to 200 ms, its card reads as the heuristics' does: the p99 its reasoning names, and the headroom
    from that."""
    model = _says({**_LLM_LATENCY, "target": 250.0, "baseline": 190.0, "headroom_pct": 31.6})
    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda *_a, **_k: model)
    await _slow_last_five_days(memory_telemetry_store, slow_ms=190.0, slow_share=0.015)

    analysis = await _analysis(heuristic_slo_agent, {"computed_latency_p99_ms": 190.0})

    [proposal] = [p for p in analysis["proposals"] if p["type"] == "latency"]
    assert proposal["reasoning"] == "Latency SLO based on normal p99 of 100 ms. Lowered from 250 ms to 200 ms, twice the normal p99."
    [action] = heuristic_slo_agent._decide_proposals([proposal], {0})
    assert action.description == (
        f"Propose latency SLO for {OPERATION} on {SERVICE}: 99% of requests under 200 ms (baseline: p99 100 ms, headroom: 100.4%)"
    )


async def test_a_lowered_card_a_person_edits_keeps_its_p99_through_the_recheck(
    client, heuristic_slo_agent, memory_telemetry_store,
):
    """The agent's card on the slow week is 200 ms on a p99 of 100 ms, and a person makes it 300 ms.
    Its headroom is from the same p99, and the next day's re-check on the same traffic keeps both:
    the card's figures don't move when nothing but the day has."""
    await _slow_last_five_days(memory_telemetry_store, slow_share=0.015)
    await _metrics(800.0)
    await _cycles(heuristic_slo_agent, 1)
    [card] = [p for p in await storage.list_slo_proposals("pending") if p.slo_type == SloType.LATENCY]
    assert card.proposed_target == 200.0 and card.observed_baseline == pytest.approx(99.8, abs=0.1)

    assert (await client.patch(f"/api/slos/proposals/{card.id}", json={"proposed_target": 300.0})).status_code == 200
    edited = await storage.get_slo_proposal(card.id)
    assert (edited.proposed_target, edited.headroom_pct) == (300.0, 200.7)
    assert edited.observed_baseline == pytest.approx(99.8, abs=0.1)

    edited.rechecked_at = _ago(days=2)  # due again
    await storage.save_slo_proposal(edited)
    await _cycles(heuristic_slo_agent, 1)

    rechecked = await storage.get_slo_proposal(card.id)
    assert rechecked.rechecked_at > _ago(hours=1)
    assert (rechecked.proposed_target, rechecked.target_edited, rechecked.headroom_pct) == (300.0, True, 200.7)
    assert rechecked.observed_baseline == pytest.approx(99.8, abs=0.1)


async def test_a_card_edited_before_a_slow_week_states_the_agents_p99_on_its_recheck(heuristic_slo_agent, memory_telemetry_store):
    """A person made a card 300 ms while the operation ran at 100 ms. Re-checked on 5 days with 1.5% of
    requests at 800 ms, it keeps the person's 300 ms and states the p99 the agent's own card does
    there, the cap's normal, not the week's 798 ms."""
    await _slow_last_five_days(memory_telemetry_store, slow_share=0.015)
    await _metrics(800.0)
    card = SloProposal(
        id=str(ULID()), agent_id="slo-agent", service_name=SERVICE, operation_name=OPERATION, slo_type=SloType.LATENCY,
        proposed_target=300.0, target_edited=True, reasoning="Latency SLO based on normal p99 of 100 ms.",
        observed_baseline=100.0, headroom_pct=200.0, data_hours=72.0, created_at=_ago(days=4),
    )
    await storage.save_slo_proposal(card)

    await heuristic_slo_agent.run_cycle()

    stored = await storage.get_slo_proposal(card.id)
    assert stored.rechecked_at is not None
    assert (stored.proposed_target, stored.headroom_pct) == (300.0, 200.7)
    assert stored.observed_baseline == pytest.approx(99.8, abs=0.1)


async def test_an_llms_target_on_a_recovered_operation_is_held_to_the_cap_its_last_week_gives(
    heuristic_slo_agent, memory_telemetry_store, monkeypatch,
):
    """10 days at 900 ms, then 4 back at 90 ms. The 14 days' median p99 is still 900 ms, so the cap
    rests on the operation's known baseline, its last week's 90 ms: 180 ms. An LLM's 1,200 ms comes
    down to it, which leaves nothing, so it isn't offered. Read from the 14 days alone, the cap
    would be 1,800 ms and 1,200 ms would be offered."""
    model = _says({**_LLM_LATENCY, "target": 1200.0, "baseline": 90.0, "headroom_pct": 1233.3})
    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda *_a, **_k: model)
    await seed_operation(history=False)
    await _hourly(memory_telemetry_store, [("SERVER", 1000.0, False, 90.0)], hours=96)
    await _hourly(memory_telemetry_store, [("SERVER", 1000.0, False, 900.0)], hours=239, first=97)

    analysis = await _analysis(heuristic_slo_agent, {"computed_latency_p99_ms": 90.0})

    assert [p for p in analysis["proposals"] if p["type"] == "latency"] == []
    assert analysis["skipped_proposals"] == [{
        "service": SERVICE, "operation": OPERATION, "target": 180.0, "slo_type": "latency",
        "reason": (  # "about" is the histogram bucket's, which 900 ms falls in
            "71.3% of requests over the last 13 days take about 910 ms, so 180 ms leaves 0% of the budget. "
            "It'll be looked at again as those requests leave the last 14 days."
        ),
    }]


async def test_an_llms_target_at_the_cap_is_left_as_it_wrote_it(heuristic_slo_agent, memory_telemetry_store, monkeypatch):
    """Exactly twice the normal p99 is within the cap: nothing is lowered, so nothing says it was."""
    model = _says({**_LLM_LATENCY, "target": 200.0, "baseline": 100.0, "headroom_pct": 100.0})
    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda *_a, **_k: model)
    await seed_operation(history=False)
    await _hourly(memory_telemetry_store, [("SERVER", 1000.0, False, 100.0)], hours=72)

    analysis = await _analysis(heuristic_slo_agent, {"computed_latency_p99_ms": 100.0})

    [proposal] = [p for p in analysis["proposals"] if p["type"] == "latency"]
    assert (proposal["target"], proposal["headroom_pct"], proposal["reasoning"]) == (200.0, 100.0, "From the LLM")


async def test_a_warning_suggests_no_threshold_past_the_cap(heuristic_slo_agent, memory_telemetry_store):
    """A 110 ms SLO on the 190 ms tail: the budget is short, and half of it needs about 190 ms, inside
    the 200 ms cap. 1.35 times the week's 164 ms p99 is 222 ms, past the cap, where no proposal goes,
    and that was the threshold it said would fit."""
    await _slow_last_five_days(memory_telemetry_store, slow_ms=190.0, slow_share=0.015)
    await save_slo(SloType.LATENCY, 110.0)
    key = OperationKey(SERVICE, OPERATION)
    heuristic_slo_agent._histories_by_tenant[get_tenant_id()] = await baseline_histories(get_tenant_id(), [key], _ago())

    [warning] = await heuristic_slo_agent._decide_target_adjustments([{
        "service": SERVICE, "operation": OPERATION, "metric": "latency_p99_ms", "direction": "loosen",
        "previous_avg": 100.0, "current_avg": 164.29, "change_pct": 64.3, "reasoning": "r",
    }])

    assert warning.description == f"Suggested 99% under 200 ms in place of 99% under 110 ms for {OPERATION} latency."
    assert warning.params["suggested_target"] == 200.0 and warning.params["past_cap"] is None
