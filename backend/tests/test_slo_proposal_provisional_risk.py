"""A proposal on under 24 h of data reads provisional, not risky, unless its budget is nearly spent.

    under 24 h, more than 10% of the budget left        ──▶ provisional
    10% or less left, at any age                        ──▶ risky
    under 24 h, no budget left to read (no share, and   ──▶ provisional: the hourly backtest has no
        latency or no measured availability)                say under a day
    24 h or more                                        ──▶ as before: roomy, tight or risky

The re-check note on a card follows the provisional flag, not the risk. A card made on a baseline
(made when its operation already had one: the server's computed one or the SDK's) isn't provisional,
so it has no re-check note, and a card that loses the flag doesn't get it back: a re-check never makes
a card provisional. Its chip still follows the risk rules.

Before, every proposal on under 24 h of data read risky, so a new operation's first card wore the
red chip whatever its budget said.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from ulid import ULID

from agenttel_server.agents.slo.agent import SloAgent, _with_sli_normals
from agenttel_server.agents.slo.recheck import evidence_update, recheck_update
from agenttel_server.agents.slo.sample import is_provisional
from agenttel_server.data.storage import storage
from agenttel_server.models.slo import ProposalRisk, SloProposal, SloType
from agenttel_server.models.telemetry_store import OperationKey, SliBucket
from agenttel_server.platform.slo.proposals import proposal_risk, risk_of
from tests.sli_traffic import OPERATION, SERVICE, seed_operation, write_traffic

NOW = datetime(2026, 11, 3, 12, 0, tzinfo=timezone.utc)
KEY = OperationKey(SERVICE, OPERATION)
L, A = SloType.LATENCY, SloType.AVAILABILITY


def _window(total: float, errors: float, since: timedelta) -> SliBucket:
    return SliBucket(start=NOW - since, total=total, errors=errors, latency_p99_ms=None)


# --- the rule, by hand ----------------------------------------------------------------------------

# (kind, objective, measured availability, share, met_pct, enough requests): the budget left each leaves
HALF_LEFT = [
    (L, 0.99, None, 0.995, 100.0, True),  # latency on its share: 0.5% slow of a 1% budget
    (A, 0.99, 0.999, 0.995, 100.0, True),  # availability on its share
    (A, 0.999, 0.9995, None, 100.0, True),  # availability with no share, on its measured rate
]


@pytest.mark.parametrize(("kind", "objective", "availability", "share", "met", "enough"), HALF_LEFT)
def test_23_hours_with_half_the_budget_left_is_provisional(kind, objective, availability, share, met, enough):
    assert risk_of(kind, objective, availability, share, met, 23.0, enough_requests=enough) == ProposalRisk.PROVISIONAL


@pytest.mark.parametrize(("kind", "objective", "availability", "share", "met", "enough"), [
    (L, 0.99, None, 1.0, 50.0, True),  # the backtest has no say under a day, as the share has the last word on a day
    (L, 0.99, None, 1.0, None, False),  # no full hour, and too few requests to read Roomy on
    (A, 0.99, 0.999, 0.99101, 100.0, True),  # just over 10% left
    (A, 0.999, 0.9995, None, 50.0, True),  # no share, and a backtest that would read risky on a day of data
    (A, 0.999, 0.9995, None, None, True),  # no share and no full hour
])
def test_under_24_hours_with_more_than_10_percent_left_is_provisional_whatever_else_it_reads(
    kind, objective, availability, share, met, enough,
):
    for hours in (0.05, 5.95, 23.9999):
        assert risk_of(kind, objective, availability, share, met, hours, enough_requests=enough) == ProposalRisk.PROVISIONAL


@pytest.mark.parametrize(("kind", "objective", "availability", "share", "met"), [
    (L, 0.99, None, 0.991, 100.0),  # exactly 10% left
    (A, 0.99, 0.999, 0.991, 100.0),
    (A, 0.999, 0.9991, None, 100.0),  # 10% at the measured rate, no share
    (L, 0.99, None, 0.98, 100.0),  # spent
    (A, 0.999, 0.998, None, 100.0),
])
def test_23_hours_with_10_percent_or_less_left_stays_risky(kind, objective, availability, share, met):
    assert risk_of(kind, objective, availability, share, met, 23.0) == ProposalRisk.RISKY


@pytest.mark.parametrize(("kind", "objective", "availability", "share", "met", "enough", "risk"), [
    (L, 0.99, None, 0.995, 100.0, True, ProposalRisk.ROOMY),
    (L, 0.99, None, 0.995, 100.0, False, ProposalRisk.TIGHT),
    (L, 0.99, None, 0.993, 100.0, True, ProposalRisk.TIGHT),
    (L, 0.99, None, 0.991, 100.0, True, ProposalRisk.RISKY),
    (A, 0.99, 0.999, 0.995, 50.0, True, ProposalRisk.ROOMY),
    (A, 0.999, 0.9995, None, 100.0, True, ProposalRisk.ROOMY),
    (A, 0.999, 0.9995, None, 96.0, True, ProposalRisk.TIGHT),
    (A, 0.999, 0.9995, None, 50.0, True, ProposalRisk.RISKY),
    (A, 0.999, 0.9995, None, None, True, ProposalRisk.RISKY),
    (L, 0.99, None, None, 100.0, True, ProposalRisk.TIGHT),
    (L, 0.99, None, None, None, True, ProposalRisk.RISKY),
])
def test_on_25_hours_the_rule_is_as_before(kind, objective, availability, share, met, enough, risk):
    for hours in (24.0, 25.0):
        assert risk_of(kind, objective, availability, share, met, hours, enough_requests=enough) == risk


# met_pct a backtest would read: Tight, Tight, Risky, and Risky with no hour to judge
NO_BUDGET_BACKTESTS = [(100.0, ProposalRisk.TIGHT), (95.0, ProposalRisk.TIGHT), (94.99, ProposalRisk.RISKY), (None, ProposalRisk.RISKY)]


@pytest.mark.parametrize("met", [met for met, _ in NO_BUDGET_BACKTESTS])
def test_under_24_hours_with_no_budget_to_read_is_provisional_not_the_backtest(met):
    """A latency card with no share, or availability with no share and no measured rate, has no
    budget left to read: under a day it reads provisional, whatever the hourly backtest says."""
    for hours in (0.05, 23.0, 23.9999):
        assert risk_of(L, 0.99, None, None, met, hours) == ProposalRisk.PROVISIONAL
        assert risk_of(A, 0.999, None, None, met, hours) == ProposalRisk.PROVISIONAL
        assert proposal_risk(0.999, None, met, hours) == ProposalRisk.PROVISIONAL


@pytest.mark.parametrize(("met", "risk"), NO_BUDGET_BACKTESTS)
def test_from_24_hours_with_no_budget_to_read_the_backtest_decides(met, risk):
    """Never Roomy, which needs half the budget left."""
    for hours in (24.0, 25.0):
        assert risk_of(L, 0.99, None, None, met, hours) == risk
        assert risk_of(A, 0.999, None, None, met, hours) == risk
        assert proposal_risk(0.999, None, met, hours) == risk


# --- on the cards the agent makes and re-checks ---------------------------------------------------


@pytest.mark.parametrize(("errors", "risk"), [
    (0, "provisional"),  # 100% left
    (50, "provisional"),  # 50% left
    (90, "risky"),  # 10% left
])
def test_a_new_card_on_23_hours_reads_by_its_budget(errors, risk):
    window = _window(10_000, errors, timedelta(hours=23))
    judged = SloAgent()._with_evidence(
        {"service": SERVICE, "operation": OPERATION, "type": "availability", "target": 0.99, "baseline": 1.0, "reasoning": "r"},
        {}, {}, {KEY: window}, NOW,
    )
    assert judged["data_hours"] == 23.0 and judged["provisional"] and judged["risk"] == risk


@pytest.mark.parametrize(("hours", "risk"), [(23.0, "provisional"), (25.0, "tight")])
def test_a_new_latency_card_with_no_share_reads_provisional_under_a_day(hours, risk):
    """No histogram to read a share on, and a backtest that met the target in 96% of its hours."""
    history = [{"hour": (NOW - timedelta(hours=h)).isoformat(), "error_rate": 0.0, "latency_p99_ms": 900.0 if h < 2 else 100.0,
                "span_count": 100} for h in range(1, 49)]
    judged = SloAgent()._with_evidence(
        {"service": SERVICE, "operation": OPERATION, "type": "latency", "target": 500, "baseline": 100.0, "reasoning": "r"},
        {"history_start": (NOW - timedelta(hours=hours)).isoformat()}, {KEY: history}, {}, NOW,
    )
    assert judged["observed_share"] is None and judged["met_pct"] is not None and 95 <= judged["met_pct"] < 99
    assert (judged["data_hours"], judged["risk"]) == (hours, risk)


@pytest.mark.parametrize(("hours", "risk"), [(23.0, "provisional"), (25.0, "tight")])
def test_a_recheck_of_a_latency_card_with_no_share_reads_provisional_under_a_day(hours, risk):
    proposal = SloProposal(
        id=str(ULID()), agent_id="slo-agent", service_name=SERVICE, operation_name=OPERATION,
        slo_type=SloType.LATENCY, proposed_target=500.0, reasoning="r", observed_baseline=100.0, headroom_pct=1.0,
        created_at=NOW - timedelta(hours=hours), provisional=True, data_hours=hours, risk=ProposalRisk.TIGHT, met_pct=96.0,
    )
    update = evidence_update(proposal, None, NOW)
    assert (update["observed_share"], update["data_hours"], update["risk"]) == (None, hours, risk)


@pytest.mark.parametrize(("errors", "risk"), [(0, "provisional"), (50, "provisional"), (90, "risky")])
def test_a_recheck_on_23_hours_reads_by_its_budget(errors, risk):
    proposal = SloProposal(
        id=str(ULID()), agent_id="slo-agent", service_name=SERVICE, operation_name=OPERATION,
        slo_type=SloType.AVAILABILITY, proposed_target=0.99, reasoning="r", observed_baseline=1.0, headroom_pct=1.0,
        created_at=NOW - timedelta(hours=23), provisional=True, data_hours=3.0, risk=ProposalRisk.RISKY, met_pct=100.0,
    )
    update = evidence_update(proposal, _window(10_000, errors, timedelta(hours=23)), NOW)
    assert update["data_hours"] == 23.0 and update["risk"] == risk


async def test_a_provisional_card_is_stored_and_listed_as_provisional(client):
    proposal = SloProposal(
        id=str(ULID()), agent_id="slo-agent", service_name=SERVICE, operation_name=OPERATION,
        slo_type=SloType.AVAILABILITY, proposed_target=0.99, reasoning="r", observed_baseline=0.999, headroom_pct=0.9,
        provisional=True, data_hours=5.0, risk=ProposalRisk.PROVISIONAL, met_pct=100.0,
    )
    await storage.save_slo_proposal(proposal)

    assert (await storage.get_slo_proposal(proposal.id)).risk == ProposalRisk.PROVISIONAL
    resp = await client.get("/api/slos/proposals?status=pending")
    assert resp.status_code == 200
    assert [p["risk"] for p in resp.json()["data"] if p["id"] == proposal.id] == ["provisional"]


async def test_a_person_editing_a_young_cards_target_gets_provisional(client, memory_telemetry_store):
    """No requests in the store to read a share on: its measured 99.99% leaves 99% of a 1% budget."""
    await seed_operation(history=False)
    proposal = SloProposal(
        id=str(ULID()), agent_id="slo-agent", service_name=SERVICE, operation_name=OPERATION,
        slo_type=SloType.AVAILABILITY, proposed_target=0.999, reasoning="r", observed_baseline=0.9999, headroom_pct=0.1,
        provisional=True, data_hours=5.0, risk=ProposalRisk.RISKY,
    )
    await storage.save_slo_proposal(proposal)

    resp = await client.patch(f"/api/slos/proposals/{proposal.id}", json={"proposed_target": 0.99})

    assert resp.status_code == 200
    assert resp.json()["data"]["risk"] == "provisional"


async def test_the_api_names_provisional_among_the_risks(client):
    schema = (await client.get("/openapi.json")).json()["components"]["schemas"]["SloProposalResponse"]
    risk = schema["properties"]["risk"]
    assert risk["enum"] == ["roomy", "tight", "risky", "provisional"]
    assert "provisional: under 24 h of data, with more than 10% of the budget left" in risk["description"]
    assert "risky: otherwise, or under 24 hours of data" not in risk["description"]


@pytest.mark.parametrize(("errors", "risk"), [(0, "provisional"), (90, "risky")])
@pytest.mark.parametrize("provisional", [True, False])
def test_a_recheck_keeps_a_baseline_card_without_the_provisional_flag(provisional, errors, risk):
    """A card made on a baseline (provisional False under a day) has no re-check note to show, and a
    re-check on under a day of the store's own data doesn't give it one; a provisional card keeps it.
    Either way the chip follows the risk rules."""
    proposal = SloProposal(
        id=str(ULID()), agent_id="slo-agent", service_name=SERVICE, operation_name=OPERATION,
        slo_type=SloType.AVAILABILITY, proposed_target=0.99, reasoning="r", observed_baseline=1.0, headroom_pct=1.0,
        created_at=NOW - timedelta(hours=3), provisional=provisional, data_hours=3.0, risk=ProposalRisk.PROVISIONAL, met_pct=100.0,
    )
    update = evidence_update(proposal, _window(10_000, errors, timedelta(hours=23)), NOW)
    assert (update["data_hours"], update["risk"], update["provisional"]) == (23.0, risk, provisional)


API_RISK = (
    "roomy: met in >= 99% of past hours with half the error budget left at the observed rate; tight: met in >= 95%; "
    "risky: after 24 h of data, anything else, and at any age 10% of the budget left or less; "
    "provisional: under 24 h of data, with more than 10% of the budget left or none to read"
)


async def test_the_api_describes_each_risk(client):
    schema = (await client.get("/openapi.json")).json()["components"]["schemas"]["SloProposalResponse"]
    assert schema["properties"]["risk"]["description"] == API_RISK


async def test_the_api_says_a_card_that_loses_the_provisional_flag_doesnt_get_it_back(client):
    schema = (await client.get("/openapi.json")).json()["components"]["schemas"]["SloProposalResponse"]
    assert schema["properties"]["provisional"]["description"] == (
        "Made on under 24 hours of data and no baseline (the server's or the SDK's). "
        "A card made on a baseline never has it, and a card that loses it doesn't get it back."
    )


# --- a card made on a baseline --------------------------------------------------------------------
# A baseline card is a card made when its operation already had a baseline: the server's computed one
# or the SDK's (has_history). It isn't provisional (the flag), so it has no re-check note, and a card
# that loses the flag doesn't get it back: a re-check never makes a card provisional. Its chip still
# follows the risk rules.


def _entry(baseline: str) -> dict[str, object]:
    """An operation 23 h into the store's data, as observe() hands it on once its SLI normals are in.

    server       the server's computed baseline, with the day of readings that keeps it
    sdk          the SDK's own (agenttel.baseline.*), with no day of readings for the server's
    sdk latency  the SDK's latency one alone
    none         the server's figures without a day of readings, which go: no baseline
    """
    entry: dict[str, object] = {
        "service": SERVICE, "operation": OPERATION, "history_start": (NOW - timedelta(hours=23)).isoformat(),
    }
    server = {"computed_baseline_error_rate": 0.0005, "baseline_error_rate": 0.0005,
              "computed_baseline_latency_p99_ms": 120.0, "baseline_latency_p99_ms": 120.0}
    normals: dict[str, float] = {}
    if baseline == "server":
        entry.update(server)
        normals = {"error_rate": 0.0005, "latency_p99_ms": 120.0}
    elif baseline == "sdk":
        entry.update(baseline_error_rate=0.0005, baseline_latency_p99_ms=120.0)
    elif baseline == "sdk latency":
        entry.update(baseline_latency_p99_ms=120.0)
    else:
        entry.update(server)
    _with_sli_normals(entry, normals)
    return entry


CARD = {"service": SERVICE, "operation": OPERATION, "type": "availability", "target": 0.99, "baseline": 1.0, "reasoning": "r"}
# 23 h of requests: all good leaves the whole budget (Provisional under a day), 0.9% bad leaves 10% (Risky)
CHIPS = [(0, "provisional"), (90, "risky")]


@pytest.mark.parametrize(("errors", "risk"), CHIPS)
@pytest.mark.parametrize("baseline", ["server", "sdk", "sdk latency"])
def test_a_card_made_on_a_baseline_isnt_provisional_and_its_chip_follows_the_risk_rules(baseline, errors, risk):
    judged = SloAgent()._with_evidence(CARD, _entry(baseline), {}, {KEY: _window(10_000, errors, timedelta(hours=23))}, NOW)
    assert (judged["data_hours"], judged["provisional"], judged["risk"]) == (23.0, False, risk)


@pytest.mark.parametrize(("errors", "risk"), CHIPS)
def test_a_card_made_with_no_baseline_is_provisional_and_its_chip_is_the_same(errors, risk):
    judged = SloAgent()._with_evidence(CARD, _entry("none"), {}, {KEY: _window(10_000, errors, timedelta(hours=23))}, NOW)
    assert (judged["data_hours"], judged["provisional"], judged["risk"]) == (23.0, True, risk)


@pytest.mark.parametrize(("errors", "risk"), CHIPS)
@pytest.mark.parametrize(("made_provisional", "baseline_today", "provisional"), [
    (False, "server", False),  # made on a baseline the operation still has
    (False, "sdk", False),
    (False, "none", False),  # made on a baseline the operation doesn't show today: still not provisional
    (True, "none", True),  # made with none, and none yet under a day
    (True, "sdk", False),  # made with none, and a baseline since
])
def test_a_recheck_doesnt_make_a_card_made_on_a_baseline_provisional(made_provisional, baseline_today, provisional, errors, risk):
    """The re-check with a target from today's data; evidence_update, the one with nothing new to propose,
    is above."""
    proposal = SloProposal(
        id=str(ULID()), agent_id="slo-agent", service_name=SERVICE, operation_name=OPERATION,
        slo_type=SloType.AVAILABILITY, proposed_target=0.99, reasoning="r", observed_baseline=1.0, headroom_pct=1.0,
        created_at=NOW - timedelta(hours=3), provisional=made_provisional, data_hours=3.0, risk=ProposalRisk.PROVISIONAL,
        met_pct=100.0,
    )
    today = is_provisional(_entry(baseline_today), 23.0)
    fresh = {"target": 0.99, "baseline": 1.0, "headroom_pct": 1.0, "reasoning": "r"}
    update = recheck_update(proposal, fresh, [], 23.0, today, NOW, _window(10_000, errors, timedelta(hours=23)))
    assert (update["data_hours"], update["provisional"], update["risk"]) == (23.0, provisional, risk)


@pytest.mark.parametrize("second", ["recheck_update", "evidence_update"])
def test_a_card_that_loses_the_provisional_flag_never_gets_it_back(second):
    """Made with no baseline under a day, the card is provisional; a re-check once the SDK's baseline has
    arrived clears the flag. A later re-check, still under a day and with no baseline showing again, leaves
    it cleared, by either re-check: a re-check never makes a card provisional. Its chip still follows the
    risk rules."""
    window = _window(10_000, 0, timedelta(hours=23))
    fresh = {"target": 0.99, "baseline": 1.0, "headroom_pct": 1.0, "reasoning": "r"}
    proposal = SloProposal(
        id=str(ULID()), agent_id="slo-agent", service_name=SERVICE, operation_name=OPERATION,
        slo_type=SloType.AVAILABILITY, proposed_target=0.99, reasoning="r", observed_baseline=1.0, headroom_pct=1.0,
        created_at=NOW - timedelta(hours=3), provisional=True, data_hours=3.0, risk=ProposalRisk.PROVISIONAL,
        met_pct=100.0,
    )
    cleared = recheck_update(proposal, fresh, [], 22.0, is_provisional(_entry("sdk"), 22.0), NOW, window)
    assert cleared["provisional"] is False
    lost = proposal.model_copy(update={"provisional": False, "data_hours": 22.0, "rechecked_at": NOW - timedelta(hours=1)})

    today = is_provisional(_entry("none"), 23.0)
    assert today  # a new card made today would be provisional
    if second == "recheck_update":
        update = recheck_update(lost, fresh, [], 23.0, today, NOW, window)
    else:
        update = evidence_update(lost, window, NOW)
    assert (update["data_hours"], update["provisional"], update["risk"]) == (23.0, False, "provisional")


@pytest.mark.parametrize("baseline_at_the_recheck", ["sdk", "none"])
async def test_the_agent_keeps_a_card_made_on_the_sdks_baseline_unflagged_through_a_recheck(
    heuristic_slo_agent, memory_telemetry_store, baseline_at_the_recheck,
):
    """The agent's own cycle: cards made on the SDK's baseline under a day of the store's data, and their re-check.

    none: by the re-check the server has figures of its own, without a day of readings, which go, so the
    operation shows no baseline that day; the cards were still made on one, so they stay unflagged."""
    await seed_operation(history=False)
    await storage.record_metrics(SERVICE, OPERATION, {"baseline_error_rate": 0.0005, "baseline_latency_p99_ms": 120.0})
    for h in range(6):
        await write_traffic(
            memory_telemetry_store, SERVICE, OPERATION, requests=1_000, errors=0, latency_ms=100.0,
            at=datetime.now(timezone.utc) - timedelta(hours=h, minutes=1),
        )

    await heuristic_slo_agent.run_cycle()
    made = await storage.list_slo_proposals("pending")
    assert {p.slo_type for p in made} == {SloType.AVAILABILITY, SloType.LATENCY}
    for p in made:
        assert (p.provisional, p.risk, p.rechecked_at) == (False, ProposalRisk.PROVISIONAL, None)
        assert p.data_hours < 24
        p.rechecked_at = datetime.now(timezone.utc) - timedelta(hours=25)
        await storage.save_slo_proposal(p)
    if baseline_at_the_recheck == "none":
        await storage.record_metrics(
            SERVICE, OPERATION, {"computed_baseline_error_rate": 0.0005, "computed_baseline_latency_p99_ms": 120.0},
        )

    await heuristic_slo_agent.run_cycle()
    for p in made:
        stored = await storage.get_slo_proposal(p.id)
        assert stored.rechecked_at > p.rechecked_at
        assert (stored.provisional, stored.risk) == (False, ProposalRisk.PROVISIONAL)


async def test_the_agent_never_flags_a_card_again_once_a_baseline_cleared_it(heuristic_slo_agent, memory_telemetry_store):
    """The agent's own cycle: cards made with no baseline under a day are provisional. Once the SDK's
    baseline arrives a re-check clears the flag; when the operation shows no baseline again, still under a
    day, the next re-check leaves it cleared."""
    await seed_operation(history=False)
    await storage.record_metrics(SERVICE, OPERATION, {"computed_span_count": 600.0})  # enough to propose
    for h in range(6):
        await write_traffic(
            memory_telemetry_store, SERVICE, OPERATION, requests=1_000, errors=0, latency_ms=100.0,
            at=datetime.now(timezone.utc) - timedelta(hours=h, minutes=1),
        )

    async def recheck() -> list[SloProposal]:
        due = datetime.now(timezone.utc) - timedelta(hours=25)
        for p in await storage.list_slo_proposals("pending"):
            p.rechecked_at = due
            await storage.save_slo_proposal(p)
        await heuristic_slo_agent.run_cycle()
        cards = await storage.list_slo_proposals("pending")
        assert all(p.rechecked_at is not None and p.rechecked_at > due for p in cards)
        return cards

    await heuristic_slo_agent.run_cycle()
    made = await storage.list_slo_proposals("pending")
    assert made and all(p.provisional and p.data_hours < 24 for p in made)

    await storage.record_metrics(SERVICE, OPERATION, {"baseline_error_rate": 0.0005, "baseline_latency_p99_ms": 120.0})
    cleared = await recheck()
    assert {p.id for p in cleared} == {p.id for p in made}
    assert all(not p.provisional and p.data_hours < 24 for p in cleared)

    # Server figures without a day of readings go, so the operation shows no baseline that day
    await storage.record_metrics(
        SERVICE, OPERATION, {"computed_baseline_error_rate": 0.0005, "computed_baseline_latency_p99_ms": 120.0},
    )
    again = await recheck()
    assert {p.id for p in again} == {p.id for p in made}
    assert all(not p.provisional and p.data_hours < 24 for p in again)
