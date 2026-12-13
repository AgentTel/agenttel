"""A proposal on under 24 h of data reads provisional, not risky, unless its budget is nearly spent.

    under 24 h, more than 10% of the budget left        ──▶ provisional
    10% or less left, at any age                        ──▶ risky
    under 24 h, no budget left to read (no share, and   ──▶ provisional: the hourly backtest has no
        latency or no measured availability)                say under a day
    24 h or more                                        ──▶ as before: roomy, tight or risky

The re-check note on a card follows the provisional flag, not the risk: a card anchored on a
baseline (the server's or the SDK's) isn't provisional, and a re-check doesn't make it so.

Before, every proposal on under 24 h of data read risky, so a new operation's first card wore the
red chip whatever its budget said.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from ulid import ULID

from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.agents.slo.recheck import evidence_update
from agenttel_server.data.storage import storage
from agenttel_server.models.slo import ProposalRisk, SloProposal, SloType
from agenttel_server.models.telemetry_store import OperationKey, SliBucket
from agenttel_server.platform.slo.proposals import proposal_risk, risk_of
from tests.sli_traffic import OPERATION, SERVICE, seed_operation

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


@pytest.mark.parametrize("provisional", [True, False])
def test_a_recheck_keeps_a_baseline_card_without_the_provisional_flag(provisional):
    """A card made on a baseline (provisional False under a day) has no re-check note to show, and a
    re-check on under a day of the store's own data doesn't give it one; a provisional card keeps it."""
    proposal = SloProposal(
        id=str(ULID()), agent_id="slo-agent", service_name=SERVICE, operation_name=OPERATION,
        slo_type=SloType.AVAILABILITY, proposed_target=0.99, reasoning="r", observed_baseline=1.0, headroom_pct=1.0,
        created_at=NOW - timedelta(hours=3), provisional=provisional, data_hours=3.0, risk=ProposalRisk.PROVISIONAL, met_pct=100.0,
    )
    update = evidence_update(proposal, _window(10_000, 0, timedelta(hours=23)), NOW)
    assert (update["data_hours"], update["risk"], update["provisional"]) == (23.0, "provisional", provisional)


API_RISK = (
    "roomy: met in >= 99% of past hours with half the error budget left at the observed rate; tight: met in >= 95%; "
    "risky: after 24 h of data, anything else, and at any age 10% of the budget left or less; "
    "provisional: under 24 h of data, with more than 10% of the budget left or none to read"
)


async def test_the_api_describes_each_risk(client):
    schema = (await client.get("/openapi.json")).json()["components"]["schemas"]["SloProposalResponse"]
    assert schema["properties"]["risk"]["description"] == API_RISK
