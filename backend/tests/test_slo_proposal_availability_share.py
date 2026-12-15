"""An availability proposal is judged on its real requests, by latency's chip rule.

    14 days of counts, every request: no SLO's corrections removed (reads.baseline_counts)
        └─▶ observed_share ──▶ budget left ──▶ risk_of ──▶ Roomy, Tight or Risky
                                  └─▶ "99% leaves 40% of the budget over the last 14 days."
    no counts ──▶ no share: "(measured X)", the chip by the hourly backtest, as before

The median of hourly values hides a burst. In this example one bad afternoon read Roomy, and
reads Tight on its real requests:

    336 hours of 1,000 requests = 336,000 requests. 333 normal hours at 0.1% = 333 failed, 3 bad hours
    of 561 = 1,683 failed: 2,016 failed, or 0.6%, so 99.40%. A 1% budget leaves 40%. The hourly
    median stays 99.90%, which leaves 90%, and 333 of 336 hours met the target: 99.11%.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from fractions import Fraction

import pytest
from ulid import ULID

from agenttel_server.agents.slo import agent as slo_agent_module
from agenttel_server.agents.slo.agent import SloAgent, _with_availability_note, share_fields
from agenttel_server.agents.slo.recheck import evidence_update, recheck_due, recheck_update
from agenttel_server.data.storage import storage
from agenttel_server.models.slo import (
    CorrectionWindow,
    ProposalRisk,
    SloProposal,
    SloType,
    format_objective,
)
from agenttel_server.models.telemetry_store import OperationKey, SliBucket
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.slo import reads
from agenttel_server.platform.slo.measure import measure_slos
from agenttel_server.platform.slo.proposals import (
    availability_note,
    budget_left_words,
    data_hours,
    enough_to_judge,
    observed_share,
    risk_of,
    strip_floor_note,
)
from agenttel_server.platform.telemetry_store import TelemetryStoreUnavailableError, telemetry_store
from agenttel_server.platform.telemetry_store.histogram import bucket_index
from tests.sli_traffic import OPERATION, SERVICE, save_slo, seed_operation, write_traffic

NOW = datetime(2026, 11, 3, 12, 0, tzinfo=timezone.utc)
KEY = OperationKey(SERVICE, OPERATION)
OLD_NOTE = "99.5% leaves 9% of the budget at the normal 99.54%, so staying at that rate would turn the zone red."


def _ago(**delta) -> datetime:
    return datetime.now(timezone.utc) - timedelta(**delta)


@pytest.fixture(params=["memory", "postgres"])
def store(request):
    """The two paths the share reads through: both run ``sli_window`` and ``sli_inside`` for real."""
    if request.param == "memory":
        return request.getfixturevalue("memory_telemetry_store")
    return telemetry_store


async def _bad_afternoon(store, *, normal_errors: float = 1.0, bad_errors: float = 561.0) -> None:
    """336 hours of 1,000 requests with ``normal_errors`` failed, the three from 24 hours ago with ``bad_errors``."""
    for h in range(336):
        errors = bad_errors if 24 <= h < 27 else normal_errors
        await write_traffic(store, SERVICE, OPERATION, requests=1000, errors=errors, at=_ago(hours=h, minutes=1))


async def _measured_normal(error_rate: float = 0.001) -> None:
    """What observe() reads as normal: the hourly median, so a burst doesn't move it."""
    await seed_operation(history=False)
    await storage.record_metrics(SERVICE, OPERATION, {
        "error_rate": error_rate, "baseline_error_rate": error_rate, "latency_p99_ms": 100.0,
        "baseline_latency_p99_ms": 100.0, "throughput_rpm": 1000 / 60,
    })


def _proposal(target: float = 0.99, *, baseline: float = 0.999, made: timedelta = timedelta(hours=5), **fields) -> SloProposal:
    return SloProposal(**{
        "id": str(ULID()), "agent_id": "slo-agent", "service_name": SERVICE, "operation_name": OPERATION,
        "slo_type": SloType.AVAILABILITY, "proposed_target": target,
        "reasoning": f"Availability SLO based on normal error rate. {OLD_NOTE}",
        "observed_baseline": baseline, "headroom_pct": 0.1, "created_at": datetime.now(timezone.utc) - made,
        "provisional": False, "data_hours": 336.0, "met_pct": 99.11, "risk": ProposalRisk.ROOMY, **fields,
    })


async def _saved(*args, **fields) -> SloProposal:
    proposal = _proposal(*args, **fields)
    await storage.save_slo_proposal(proposal)
    return proposal


def _window(total: float, errors: float, start: datetime = NOW - timedelta(days=14)) -> SliBucket:
    return SliBucket(start=start, total=total, errors=errors, latency_p99_ms=None)


# --- the rule, by hand ----------------------------------------------------------------------------


def test_the_mocks_bad_afternoon_reads_roomy_today_and_tight_on_real_requests():
    # Today: 99.90% measured leaves 90%, in 99.11% of past hours: roomy.
    assert risk_of(SloType.AVAILABILITY, 0.99, 0.999, None, 99.11, 336.0) == ProposalRisk.ROOMY
    # 2,016 failed of 336,000 is 99.40%, which leaves 40%: tight, whatever the hours say.
    share = observed_share(SloType.AVAILABILITY, 0.99, _window(336_000, 2_016))
    assert share == 0.994
    assert risk_of(SloType.AVAILABILITY, 0.99, 0.999, share, 99.11, 336.0) == ProposalRisk.TIGHT


@pytest.mark.parametrize(("share", "met", "hours", "enough", "risk"), [
    (0.995, 100.0, 336.0, True, ProposalRisk.ROOMY),  # exactly half left
    (0.99499, 100.0, 336.0, True, ProposalRisk.TIGHT),  # just under half
    (0.995, 80.0, 336.0, True, ProposalRisk.ROOMY),  # the share decides over the backtest
    (0.9995, 100.0, 336.0, False, ProposalRisk.TIGHT),  # too few requests to read Roomy on
    (0.99101, 100.0, 336.0, True, ProposalRisk.TIGHT),  # just over 10%
    (0.991, 100.0, 336.0, True, ProposalRisk.RISKY),  # exactly 10%
    (0.98, 100.0, 336.0, True, ProposalRisk.RISKY),  # spent
    (1.0, 100.0, 23.9, True, ProposalRisk.PROVISIONAL),  # under 24 h, more than 10% left
    (0.991, 100.0, 23.9, True, ProposalRisk.RISKY),  # under 24 h, 10% left
    (1.0, None, 336.0, True, ProposalRisk.ROOMY),  # no full hour to backtest, and real counts
])
def test_availability_and_latency_read_one_chip_rule(share, met, hours, enough, risk):
    for slo_type, objective in ((SloType.AVAILABILITY, 0.99), (SloType.LATENCY, 0.99)):
        assert risk_of(slo_type, objective, 0.999, share, met, hours, enough_requests=enough) == risk


@pytest.mark.parametrize(("baseline", "met", "hours", "risk"), [
    (0.999, 99.11, 336.0, ProposalRisk.ROOMY),
    (0.994, 99.11, 336.0, ProposalRisk.TIGHT),  # under half left
    (0.999, 98.0, 336.0, ProposalRisk.TIGHT),
    (0.999, 90.0, 336.0, ProposalRisk.RISKY),
    (0.991, 100.0, 336.0, ProposalRisk.RISKY),  # 10% left
    (0.999, 100.0, 23.9, ProposalRisk.PROVISIONAL),  # under 24 h, 90% left
    (0.991, 100.0, 23.9, ProposalRisk.RISKY),  # under 24 h, 10% left
    (0.999, None, 336.0, ProposalRisk.RISKY),
])
def test_with_no_counts_the_chip_keeps_todays_rule(baseline, met, hours, risk):
    assert risk_of(SloType.AVAILABILITY, 0.99, baseline, None, met, hours) == risk


@pytest.mark.parametrize(("target", "share", "start", "note"), [
    (0.99, 0.994, NOW - timedelta(days=14), "99% leaves 40% of the budget over the last 14 days."),
    (0.99, 0.994, NOW - timedelta(days=9), "99% leaves 40% of the budget over the last 9 days."),
    (0.99, 0.994, NOW - timedelta(hours=9), "99% leaves 40% of the budget over the last 9 hours."),
    (0.99, 0.9999, NOW - timedelta(days=14), "99% leaves 99% of the budget over the last 14 days."),
    (0.9945, 0.995, NOW - timedelta(days=14), "99.45% leaves 9% of the budget over the last 14 days, so staying at that rate would turn the zone red."),
    (0.99, 0.98, NOW - timedelta(days=14), "99% leaves 0% of the budget over the last 14 days, so staying at that rate would turn the zone red."),
    # Exactly 10% is the red zone's edge, whatever the float for it: 99.5% works out at 0.10000000000000087.
    (0.995, 0.9955, NOW - timedelta(days=14), "99.5% leaves 10% of the budget over the last 14 days, so staying at that rate would turn the zone red."),
    (0.9, 0.91, NOW - timedelta(days=14), "90% leaves 10% of the budget over the last 14 days, so staying at that rate would turn the zone red."),
    (0.99, 0.991, NOW - timedelta(days=14), "99% leaves 10% of the budget over the last 14 days, so staying at that rate would turn the zone red."),
])
def test_the_reason_reads_as_the_mock_does(target, share, start, note):
    total = 1_000_000.0
    noted = _with_availability_note(
        {"type": "availability", "target": target, "reasoning": "From the baseline."},
        0.999, _window(total, total * (1 - share), start), NOW,
    )
    assert noted["reasoning"] == f"From the baseline. {note}"


def test_with_no_counts_the_reason_keeps_the_normal_rate():
    empty = _window(0.0, 0.0)
    for window in (None, empty):
        noted = _with_availability_note({"type": "availability", "target": 0.9945, "reasoning": "r"}, 0.995, window, NOW)
        assert noted["reasoning"] == "r 99.45% leaves 9% of the budget at the normal 99.50%, so staying at that rate would turn the zone red."
    roomy = {"type": "availability", "target": 0.99, "reasoning": "r"}
    assert _with_availability_note(roomy, 0.995, None, NOW) == roomy


@pytest.mark.parametrize(("target", "normal"), [(0.995, 0.9955), (0.9, 0.91), (0.99, 0.991)])
def test_with_no_counts_exactly_ten_percent_warns_as_the_chip_does(target, normal):
    assert risk_of(SloType.AVAILABILITY, target, normal, None, 100.0, 336.0) == ProposalRisk.RISKY
    note = availability_note(target, normal, None, NOW)
    assert note is not None and "leaves 10% of the budget at the normal" in note


def test_a_target_with_no_budget_to_leave_says_nothing_about_it():
    """Over 1 stays what it is, for Accept to refuse: no "150% leaves 0%"."""
    over = {"type": "availability", "target": 1.5, "reasoning": "r"}
    assert _with_availability_note(over, 0.995, _window(1000, 1), NOW) == over


def test_the_card_reads_budget_left_on_the_share_then_the_baseline():
    assert _proposal(observed_share=0.994).observed_budget_left == 0.4
    assert _proposal(observed_share=0.0).observed_budget_left == 0.0  # all failed is 0, not "no share"
    assert _proposal().observed_budget_left == 0.9
    assert _proposal(baseline=0.0).observed_budget_left is None


def test_share_fields_are_the_same_as_latencys():
    start = NOW - timedelta(days=9)
    assert share_fields(SloType.AVAILABILITY, 0.99, _window(1000, 10, start)) == {
        "observed_share": 0.99, "observed_share_from": start.isoformat(), "observed_share_days": 14,
    }
    assert share_fields(SloType.AVAILABILITY, 0.99, _window(0, 0)) == {
        "observed_share": None, "observed_share_from": None, "observed_share_days": None,
    }


# --- real counts, with a new proposal -------------------------------------------------------------


async def test_a_new_proposal_on_the_mocks_afternoon(store):
    """As an LLM proposes it, 99% and all: the target is what's offered, the share only judges it."""
    await _measured_normal()
    await _bad_afternoon(store)
    now = datetime.now(timezone.utc)
    history = (await reads.baseline_histories(get_tenant_id(), [KEY], now))[KEY]
    agent = SloAgent()
    asked = {"service": SERVICE, "operation": OPERATION, "type": "availability", "target": 0.99, "baseline": 0.999, "headroom_pct": 0.9, "reasoning": "From the baseline."}
    entry = {"baseline_error_rate": 0.001, "history_start": _ago(days=14).isoformat()}

    today = agent._with_evidence(asked, entry, {KEY: history}, {}, now)
    counts = await reads.baseline_counts(get_tenant_id(), [KEY], now)
    judged = agent._with_evidence(asked, entry, {KEY: history}, counts, now)

    assert today["risk"] == "roomy" and today["observed_share"] is None and today["reasoning"] == "From the baseline."
    assert 99.0 <= judged["met_pct"] == today["met_pct"] < 99.2  # all but those 3, of the whole hours held
    assert judged["risk"] == "tight"
    assert judged["observed_share"] == pytest.approx(0.994)
    assert judged["observed_share_days"] == 14
    # Its first request was 335 h 1 min ago: "the last 13 days", rounded down as its Data row's "13 d 23 h" is
    assert judged["reasoning"] == "From the baseline. 99% leaves 40% of the budget over the last 13 days."
    # The figures a card shows, and what it's offered: neither moves on the share.
    assert (judged["target"], judged["baseline"]) == (today["target"], today["baseline"]) == (0.99, 0.999)


async def test_the_agents_own_new_proposal_carries_a_share(heuristic_slo_agent, store):
    """All of it: the heuristics, the action, the handler and the row. 0.1% and steady: the heuristic's
    target is 99.8%, and 99.90% on real requests leaves half of its 0.2%. It was 99.89%, of whose 0.11%
    they left 9%: red the day it was accepted."""
    await _measured_normal()
    await storage.record_metrics(SERVICE, OPERATION, {"computed_span_count": 600.0})
    for h in range(48):
        await write_traffic(store, SERVICE, OPERATION, requests=1000, errors=1, at=_ago(hours=h, minutes=1))

    await heuristic_slo_agent.run_cycle()

    [card] = [p for p in await storage.list_slo_proposals("pending") if p.slo_type == SloType.AVAILABILITY]
    assert card.observed_share == pytest.approx(0.999)
    assert card.observed_share_days == 14
    assert abs((card.observed_share_from - _ago(hours=47, minutes=1)).total_seconds()) < 3700
    assert card.proposed_target == 0.998
    assert card.observed_budget_left == 0.5
    assert card.reasoning.endswith("99.8% leaves 50% of the budget over the last 47 hours.")
    assert card.risk == ProposalRisk.ROOMY


async def test_a_young_operation_names_its_real_span(store):
    """9 days of 1,000 requests an hour: 216,000, 1,296 failed is 0.6%, 99.40%, leaving 40% of 1%."""
    await _measured_normal()
    for h in range(9 * 24):
        await write_traffic(store, SERVICE, OPERATION, requests=1000, errors=6, at=_ago(hours=h, minutes=1))
    now = datetime.now(timezone.utc)

    window = (await reads.baseline_counts(get_tenant_id(), [KEY], now))[KEY]

    assert window.total == pytest.approx(216_000) and window.errors == pytest.approx(1_296)
    assert abs((window.start - _ago(days=9)).total_seconds()) < 3700  # its first request, not 14 days ago
    noted = _with_availability_note({"type": "availability", "target": 0.99, "reasoning": "r"}, 0.999, window, now)
    # Its first request was 8 d 23 h 1 min ago: "the last 8 days", rounded down as its Data row's "8 d 23 h" is
    assert noted["reasoning"] == "r 99% leaves 40% of the budget over the last 8 days."
    assert share_fields(SloType.AVAILABILITY, 0.99, window)["observed_share_from"] == window.start.isoformat()


async def test_under_24_hours_reads_provisional_however_it_looks(store):
    await _measured_normal()
    for h in range(5):
        await write_traffic(store, SERVICE, OPERATION, requests=100_000, at=_ago(hours=h, minutes=1))
    window = (await reads.baseline_counts(get_tenant_id(), [KEY], datetime.now(timezone.utc)))[KEY]
    agent = SloAgent()

    judged = agent._with_evidence(
        {"service": SERVICE, "operation": OPERATION, "type": "availability", "target": 0.99, "baseline": 1.0, "reasoning": "r"},
        {"history_start": _ago(hours=5).isoformat()}, {KEY: []}, {KEY: window}, datetime.now(timezone.utc),
    )

    assert judged["observed_share"] == 1.0 and judged["risk"] == "provisional"
    assert judged["reasoning"] == "r 99% leaves 100% of the budget over the last 4 hours."


@pytest.mark.parametrize(("requests", "risk"), [
    (499.0, ProposalRisk.TIGHT),  # 1% of 499 allows under 5 failures: too few to read Roomy on
    (500.0, ProposalRisk.ROOMY),  # allows exactly 5
])
async def test_low_traffic_never_reads_roomy(store, requests, risk):
    """No failures at all, so 100% left, on a little traffic each day for 14 days."""
    await _measured_normal()
    for day in range(14):
        await write_traffic(store, SERVICE, OPERATION, requests=requests / 14, at=_ago(days=day, minutes=1))
    window = (await reads.baseline_counts(get_tenant_id(), [KEY], datetime.now(timezone.utc)))[KEY]
    assert window.total == pytest.approx(requests)

    update = recheck_update(
        _proposal(), {"target": 0.99, "baseline": 0.999, "headroom_pct": 0.9, "reasoning": "r"}, [], 336.0, False,
        datetime.now(timezone.utc), window,
    )

    assert update["observed_share"] == 1.0 and update["risk"] == risk.value


async def test_with_no_counts_the_share_stays_null():
    assert await reads.baseline_counts(get_tenant_id(), [], NOW) == {}
    await _measured_normal()
    window = (await reads.baseline_counts(get_tenant_id(), [KEY], datetime.now(timezone.utc))).get(KEY)
    assert observed_share(SloType.AVAILABILITY, 0.99, window) is None


# --- a correction inside the window ---------------------------------------------------------------


async def _correct(slo_id: str, start: datetime, end: datetime) -> None:
    await storage.create_correction_window(CorrectionWindow(
        id=str(ULID()), slo_id=slo_id, start=start, end=end, reason="planned", created_by="ops",
    ))


async def _held_by(where: str) -> list[str]:
    """SLOs holding a correction: the operation's own (one of them, or both), or others."""
    if where == "its latency SLO":
        return [(await save_slo(SloType.LATENCY, 300.0)).id]
    if where == "both its SLOs":
        return [(await save_slo(SloType.LATENCY, 300.0)).id, (await save_slo(SloType.AVAILABILITY, 0.995)).id]
    return [(await save_slo(SloType.AVAILABILITY, 0.99, operation="GET /other")).id, (await save_slo(SloType.AVAILABILITY, 0.99, operation=None)).id]


@pytest.mark.parametrize("where", ["its latency SLO", "both its SLOs", "another operation's and the service's"])
async def test_no_slos_correction_comes_off_the_share(store, where):
    """The SLO an accept creates starts with no correction windows: a correction belongs to the SLO it was
    added on, not to the operation. So the share counts every request wherever one is: 336,000, 2,016
    failed, 99.40%, Tight at 99%. Taking the afternoon out read 333,000 and 333: 99.90%, Roomy."""
    await _measured_normal()
    await _bad_afternoon(store)
    now = datetime.now(timezone.utc)

    before = (await reads.baseline_counts(get_tenant_id(), [KEY], now))[KEY]
    for slo_id in await _held_by(where):
        await _correct(slo_id, _ago(hours=26, minutes=30), _ago(hours=23, minutes=30))
    after = (await reads.baseline_counts(get_tenant_id(), [KEY], now))[KEY]

    assert (before.total, before.errors) == (pytest.approx(336_000), pytest.approx(2_016))
    assert (after.total, after.errors, after.start) == (before.total, before.errors, before.start)
    share = observed_share(SloType.AVAILABILITY, 0.99, after)
    assert share == pytest.approx(0.994)
    assert risk_of(SloType.AVAILABILITY, 0.99, 0.999, share, 99.11, 336.0) == ProposalRisk.TIGHT


async def test_a_correction_over_all_of_it_still_leaves_the_requests(store):
    """3,000 requests, 1,500 failed, all under a correction on the operation's latency SLO: an SLO made from
    the card would count them, so the card does, 50%. Read without them it had no counts at all."""
    await _measured_normal()
    for h in range(3):
        await write_traffic(store, SERVICE, OPERATION, requests=1000, errors=500, at=_ago(hours=h, minutes=1))
    slo = await save_slo(SloType.LATENCY, 300.0)
    await _correct(slo.id, _ago(hours=4), _ago(seconds=-60))

    window = (await reads.baseline_counts(get_tenant_id(), [KEY], datetime.now(timezone.utc)))[KEY]

    assert (window.total, window.errors) == (pytest.approx(3_000), pytest.approx(1_500))
    assert observed_share(SloType.AVAILABILITY, 0.99, window) == pytest.approx(0.5)


async def test_a_latency_proposals_read_keeps_what_a_correction_covers(store):
    """As availability's does: neither kind's share takes another SLO's corrections out."""
    await _measured_normal()
    await _bad_afternoon(store)
    slo = await save_slo(SloType.LATENCY, 300.0)
    await _correct(slo.id, _ago(hours=26, minutes=30), _ago(hours=23, minutes=30))

    window = (await reads.baseline_windows(get_tenant_id(), [KEY], datetime.now(timezone.utc)))[KEY]

    assert window.total == pytest.approx(336_000)


# --- a correction on another SLO of the operation, through the agent -------------------------------

TWIN = "POST /refund"
SPENT = "leaves 0% of the budget over the last 47 hours, so staying at that rate would turn the zone red."


async def _measured_with_a_burst(store, operation: str) -> None:
    """What the agent proposes from: a steady 0.1% normal, 48 hours of 1,000 requests with 1 failed,
    and a burst of 2,000 with 400 failed 6.5 hours ago. 50,000 requests and 448 failed: 99.104%."""
    await seed_operation(operation=operation, history=False)
    await storage.record_metrics(SERVICE, operation, {
        "error_rate": 0.001, "baseline_error_rate": 0.001, "latency_p99_ms": 100.0,
        "baseline_latency_p99_ms": 100.0, "throughput_rpm": 1000 / 60, "computed_span_count": 600.0,
    })
    for h in range(48):
        await write_traffic(store, SERVICE, operation, requests=1000, errors=1, at=_ago(hours=h, minutes=1))
    await write_traffic(store, SERVICE, operation, requests=2000, errors=400, at=_ago(hours=6, minutes=30))


async def _burst_corrected(operation: str) -> None:
    """The operation's latency SLO, with a correction over the burst and nothing else."""
    slo = await save_slo(SloType.LATENCY, 300.0, operation=operation)
    await _correct(slo.id, _ago(hours=6, minutes=35), _ago(hours=6, minutes=25))


def _availability_cards(proposals) -> dict[str, SloProposal]:
    return {p.operation_name: p for p in proposals if p.slo_type == SloType.AVAILABILITY}


async def test_a_new_card_reads_the_same_as_its_twin_without_the_correction(heuristic_slo_agent, store):
    """Two operations with the same traffic, each with a latency SLO, only one with a correction over the
    burst. Their availability cards are the same: the target, which the agent picks from the operation's
    normal and hourly readings, never read the share, and the share, budget left, risk word and reason
    count the burst on both. With the burst taken out the corrected one read 99.90%."""
    await _measured_with_a_burst(store, OPERATION)
    await _measured_with_a_burst(store, TWIN)
    await _burst_corrected(OPERATION)
    await save_slo(SloType.LATENCY, 300.0, operation=TWIN)

    await heuristic_slo_agent.run_cycle()

    cards = _availability_cards(await storage.list_slo_proposals("pending"))
    corrected, twin = cards[OPERATION], cards[TWIN]
    assert corrected.proposed_target == twin.proposed_target
    assert corrected.observed_share == twin.observed_share == pytest.approx(0.99104)
    assert corrected.observed_budget_left == twin.observed_budget_left == 0.0
    assert corrected.risk == twin.risk == ProposalRisk.RISKY
    assert corrected.reasoning == twin.reasoning
    assert corrected.reasoning.endswith(f"{format_objective(corrected.proposed_target)} {SPENT}")


async def test_a_pending_cards_share_moves_at_its_next_daily_check(heuristic_slo_agent, store):
    """A card stored before this change, with the burst taken out (99.90%), keeps those figures until its
    daily re-check, 24 hours after it was made or last checked; then it reads 99.104% and 0% left. Its
    target, which the agent picks from the operation's normal, doesn't move."""
    await _measured_with_a_burst(store, OPERATION)
    await _burst_corrected(OPERATION)
    await heuristic_slo_agent.run_cycle()
    made = _availability_cards(await storage.list_slo_proposals("pending"))[OPERATION]
    stored_before = made.model_copy(update={"observed_share": 0.999, "reasoning": "As stored before."})
    await storage.save_slo_proposal(stored_before)

    heuristic_slo_agent._last_fingerprint_by_tenant.clear()
    await heuristic_slo_agent.run_cycle()
    waiting = await storage.get_slo_proposal(made.id)
    assert waiting.rechecked_at is None
    assert (waiting.observed_share, waiting.reasoning) == (0.999, "As stored before.")

    # Its last check a day ago, under the old read: the daily one is due.
    yesterday = _ago(hours=24, minutes=1)
    await storage.save_slo_proposal(waiting.model_copy(update={"rechecked_at": yesterday}))
    heuristic_slo_agent._last_fingerprint_by_tenant.clear()
    await heuristic_slo_agent.run_cycle()

    stored = await storage.get_slo_proposal(made.id)
    assert stored.rechecked_at > yesterday
    assert stored.observed_share == pytest.approx(0.99104)
    assert stored.observed_budget_left == 0.0 < stored_before.observed_budget_left
    assert stored.risk == ProposalRisk.RISKY
    assert stored.reasoning.endswith(f"{format_objective(made.proposed_target)} {SPENT}")
    assert (stored.proposed_target, stored.previous_target) == (made.proposed_target, None)


# --- what happens to pending cards at their first re-check ----------------------------------------


async def test_a_pending_card_is_filled_on_the_first_run_chip_and_reason_moving_target_not(heuristic_slo_agent, store):
    """Made 5 hours ago under the old rule: due at once, as a latency card without a share is.

    This module's example a hundred times smaller, at the target the heuristic gives a critical service:
    99.99%, of which the normal 99.999% leaves 90%, so Roomy today. 20.16 failed of 336,000 (16.83
    of them in 3 hours) is 99.994%, which leaves 40%: Tight.
    """
    await _measured_normal(0.00001)
    await _bad_afternoon(store, normal_errors=0.01, bad_errors=5.61)
    card = await _saved(0.9999, baseline=0.99999)
    assert card.risk == ProposalRisk.ROOMY and card.observed_budget_left == 0.9

    await heuristic_slo_agent.run_cycle()

    stored = await storage.get_slo_proposal(card.id)
    assert stored.status == "pending"
    assert stored.risk == ProposalRisk.TIGHT
    assert stored.observed_share == pytest.approx(0.99994)
    assert stored.observed_budget_left == 0.4
    assert stored.observed_share_days == 14
    assert stored.observed_share_from is not None
    assert "of the budget at the normal" not in stored.reasoning  # the note on the normal rate went
    assert stored.reasoning.endswith("99.99% leaves 40% of the budget over the last 13 days.")  # from 13 d 23 h ago
    # What's offered and what was measured stay.
    assert stored.proposed_target == 0.9999
    assert stored.previous_target is None
    assert stored.observed_baseline == 0.99999
    checked = stored.rechecked_at
    assert checked is not None

    # Then the daily clock, as any other card.
    heuristic_slo_agent._last_fingerprint_by_tenant.clear()
    await heuristic_slo_agent.run_cycle()
    assert (await storage.get_slo_proposal(card.id)).rechecked_at == checked


async def test_a_pending_card_with_no_counts_isnt_touched_every_cycle(heuristic_slo_agent):
    await _measured_normal()
    card = await _saved(0.996)
    assert recheck_due(card, datetime.now(timezone.utc))

    actions = await heuristic_slo_agent.run_cycle()

    stored = await storage.get_slo_proposal(card.id)
    assert "recheck_slo_proposals" not in [a.action_type for a in actions]
    assert stored.rechecked_at is None
    assert (stored.observed_share, stored.observed_share_from, stored.observed_share_days) == (None, None, None)
    assert stored.risk == ProposalRisk.ROOMY
    assert OLD_NOTE in stored.reasoning
    assert stored.observed_budget_left == 0.75  # at the measured 99.90%


async def test_a_day_on_with_no_counts_the_chip_is_todays_rule(heuristic_slo_agent):
    await _measured_normal()
    card = await _saved(0.996, made=timedelta(hours=30))

    await heuristic_slo_agent.run_cycle()

    stored = await storage.get_slo_proposal(card.id)
    assert stored.rechecked_at is not None
    assert stored.observed_share is None
    # No hour to backtest, and with no counts under 24 h of data: the budget left at the measured rate decides
    assert stored.met_pct is None and stored.data_hours < 24
    assert stored.risk == (ProposalRisk.RISKY if stored.observed_budget_left <= 0.1 else ProposalRisk.PROVISIONAL)


async def test_a_target_a_person_chose_waits_for_its_daily_check_and_is_kept(heuristic_slo_agent, store):
    """The rule latency has: a person's target isn't "missing" a share. PATCH reads one from now on."""
    await _measured_normal()
    await _bad_afternoon(store)
    recent = await _saved(0.99, target_edited=True)
    day_old = await _saved(0.99, target_edited=True, made=timedelta(hours=25), operation_name="GET /other")
    await seed_operation(operation="GET /other", history=False)
    await storage.record_metrics(SERVICE, "GET /other", {"error_rate": 0.001, "baseline_error_rate": 0.001, "latency_p99_ms": 100.0, "throughput_rpm": 16.0})
    for h in range(336):
        await write_traffic(store, SERVICE, "GET /other", requests=1000, errors=6, at=_ago(hours=h, minutes=1))

    await heuristic_slo_agent.run_cycle()

    assert (await storage.get_slo_proposal(recent.id)).rechecked_at is None
    stored = await storage.get_slo_proposal(day_old.id)
    assert stored.proposed_target == 0.99 and stored.target_edited
    assert stored.observed_share == pytest.approx(0.994)
    assert stored.risk == ProposalRisk.TIGHT
    assert "of the budget at the normal" not in stored.reasoning  # it was about the target the agent had


async def test_a_snoozed_card_waits_for_its_snooze(heuristic_slo_agent, store):
    await _measured_normal()
    await _bad_afternoon(store)
    card = await _saved(0.996, status="snoozed", snoozed_until=_ago(days=-1))

    await heuristic_slo_agent.run_cycle()

    stored = await storage.get_slo_proposal(card.id)
    assert stored.status == "snoozed" and stored.observed_share is None


async def test_a_card_with_no_traffic_today_is_filled_from_the_stores_history(heuristic_slo_agent, store):
    """Nothing in today's metrics to propose from: the target stays, and the note follows the share."""
    await _measured_normal()
    quiet = "GET /quiet"
    await write_traffic(store, SERVICE, OPERATION, requests=1000, at=_ago(hours=1))
    for h in range(336):
        await write_traffic(store, SERVICE, quiet, requests=1000, errors=6, at=_ago(hours=h, minutes=1))
    card = await _saved(0.99, operation_name=quiet, reasoning=f"Set from the baseline. This is a well-calibrated target. {OLD_NOTE}")

    await heuristic_slo_agent.run_cycle()

    stored = await storage.get_slo_proposal(card.id)
    assert stored.proposed_target == 0.99
    assert stored.observed_share == pytest.approx(0.994)
    assert stored.risk == ProposalRisk.TIGHT
    assert stored.reasoning == "Set from the baseline. 99% leaves 40% of the budget over the last 13 days."  # 13 d 23 h


def test_the_evidence_only_path_says_the_same_as_a_recheck():
    update = evidence_update(_proposal(reasoning=f"Set. {OLD_NOTE}", observed_share=None), _window(336_000, 2_016), NOW)
    assert update["reasoning"] == "Set. 99% leaves 40% of the budget over the last 14 days."
    assert update["risk"] == "tight"
    assert update["observed_share"] == 0.994


async def test_a_card_with_a_share_stays_as_it_is_when_the_store_cant_answer(heuristic_slo_agent, monkeypatch, memory_telemetry_store):
    """Not read as no counts: a Tight chip doesn't go back to Roomy for a blip."""
    await _measured_normal()
    await _bad_afternoon(memory_telemetry_store)
    card = await _saved(0.99, made=timedelta(hours=30), observed_share=0.994, risk=ProposalRisk.TIGHT)

    async def down(*args, **kwargs):
        raise TelemetryStoreUnavailableError("down")

    monkeypatch.setattr(slo_agent_module, "baseline_counts", down)
    await heuristic_slo_agent.run_cycle()

    stored = await storage.get_slo_proposal(card.id)
    assert stored.observed_share == 0.994 and stored.risk == ProposalRisk.TIGHT
    assert stored.rechecked_at is None


async def test_a_new_proposal_is_still_offered_when_the_counts_cant_be_read(heuristic_slo_agent, monkeypatch, memory_telemetry_store):
    await _measured_normal(0.00001)
    await storage.record_metrics(SERVICE, OPERATION, {"computed_span_count": 600.0})
    for h in range(48):
        await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=0.01, at=_ago(hours=h, minutes=1))

    async def down(*args, **kwargs):
        raise TelemetryStoreUnavailableError("down")

    monkeypatch.setattr(slo_agent_module, "baseline_counts", down)
    await heuristic_slo_agent.run_cycle()

    [card] = [p for p in await storage.list_slo_proposals("pending") if p.slo_type == SloType.AVAILABILITY]
    assert card.observed_share is None
    assert card.met_pct == 100.0 and card.risk == ProposalRisk.ROOMY  # 99.999% leaves 90% of 0.01%, by today's rule

    # The next run fills it.
    monkeypatch.undo()
    assert recheck_due(card, datetime.now(timezone.utc))


# --- a person's edit, and what the API serves ------------------------------------------------------


async def test_editing_the_target_reads_the_share_and_takes_the_note(client, store):
    """99.5%: 99.40% leaves nothing. A person sees it at once, and no sentence about the target gone."""
    await _measured_normal()
    await _bad_afternoon(store)
    card = await _saved(0.99, reasoning="Based on it. 99% leaves 40% of the budget over the last 14 days.")

    resp = await client.patch(f"/api/slos/proposals/{card.id}", json={"proposed_target": 0.995})

    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["observed_share"] == pytest.approx(0.994)
    assert data["observed_share_days"] == 14
    assert data["observed_budget_left"] == 0.0
    assert data["risk"] == "risky"
    assert data["reasoning"] == "Based on it."


async def test_the_api_serves_the_share_on_availability(client, store):
    await _measured_normal()
    await _bad_afternoon(store)
    filled = await _saved(0.99, observed_share=0.994, observed_share_from=_ago(days=9), observed_share_days=14, risk=ProposalRisk.TIGHT)
    empty = await _saved(0.99, operation_name="GET /other")

    cards = {c["id"]: c for c in (await client.get("/api/slos/proposals?status=pending")).json()["data"]}

    assert cards[filled.id]["observed_share"] == 0.994
    assert cards[filled.id]["observed_share_days"] == 14
    assert cards[filled.id]["observed_share_from"] is not None
    assert cards[filled.id]["observed_budget_left"] == 0.4
    assert cards[empty.id]["observed_share"] is None
    assert cards[empty.id]["observed_budget_left"] == 0.9


# --- the card and the SLO it would become, at the borders ------------------------------------------


@pytest.mark.parametrize(("target", "total", "errors", "risk", "left", "red"), [
    # At 99.99%, the critical tier's ceiling, the share's sixth place is 1% of the budget.
    (0.9999, 10_000_000, 504, ProposalRisk.TIGHT, 0.49, False),  # 49.6% left can't read as half
    (0.9999, 10_000_000, 500, ProposalRisk.ROOMY, 0.5, False),  # exactly half is half
    (0.9999, 10_000_000, 897, ProposalRisk.TIGHT, 0.1, False),  # 10.3% left is over the red line, though it reads 10%
    (0.9999, 10_000_000, 900, ProposalRisk.RISKY, 0.1, True),  # exactly 10%
    (0.9999, 10_000_000, 995, ProposalRisk.RISKY, 0.0, True),  # 0.5% left
    (0.99999, 10_000_000, 96, ProposalRisk.RISKY, 0.04, True),  # an edited 99.999%: 4%, not 0%
    # 49.99996%: under half for the chip as for the sentence. Then at 8,000 requests a second, 4 failures
    # over half at 99.99%, which 9 places would round away.
    (0.99, 1_000_000_000, 5_000_004, ProposalRisk.TIGHT, 0.49, False),
    (0.9999, 10_000_000_000, 500_004, ProposalRisk.TIGHT, 0.49, False),
])
def test_the_card_agrees_with_the_budget_it_would_become(target, total, errors, risk, left, red):
    window = _window(total, errors)
    share = observed_share(SloType.AVAILABILITY, target, window)

    assert risk_of(SloType.AVAILABILITY, target, 0.99999, share, 100.0, 336.0) == risk
    assert _proposal(target, observed_share=share).observed_budget_left == left
    note = availability_note(target, 0.99999, window, NOW)
    assert f"leaves {left * 100:.0f}% of the budget" in note
    assert ("turn the zone red" in note) == red


def test_a_new_proposal_reads_its_share_whole():
    """Through the agent, which caps a target at 99.99%: 49.6% left, Tight, and says 49%."""
    window = _window(10_000_000, 504)
    judged = SloAgent()._with_evidence(
        {"service": SERVICE, "operation": OPERATION, "type": "availability", "target": 0.9999, "baseline": 0.99999, "reasoning": "r"},
        {"history_start": window.start.isoformat()}, {}, {KEY: window}, NOW,
    )
    assert judged["risk"] == "tight"
    assert judged["reasoning"] == "r 99.99% leaves 49% of the budget over the last 14 days."


async def test_the_card_and_the_slo_read_the_same_budget_on_real_requests(memory_telemetry_store):
    """10 million requests, 504 failed, at 99.99%: 1,000 allowed, so 49.6% left."""
    await seed_operation(history=False)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=10_000_000, errors=504, at=_ago(days=2))
    now = datetime.now(timezone.utc)
    window = (await reads.baseline_counts(get_tenant_id(), [KEY], now))[KEY]

    share = observed_share(SloType.AVAILABILITY, 0.9999, window)
    slo = await save_slo(SloType.AVAILABILITY, 0.9999)
    budget = (await measure_slos(get_tenant_id(), [slo]))[slo.id].budget

    assert budget.budget_remaining == pytest.approx(0.496)
    assert _proposal(0.9999, observed_share=share).observed_budget_left == 0.49
    assert risk_of(SloType.AVAILABILITY, 0.9999, 0.99999, share, 100.0, 48.0) == ProposalRisk.TIGHT


@pytest.mark.parametrize("target", ["0.9", "0.95", "0.97", "0.98", "0.99", "0.995", "0.998", "0.999", "0.9995", "0.9999", "0.99995", "0.99999"])
def test_chip_words_and_clause_follow_the_exact_budget_around_each_border(target):
    """Worked in exact fractions, a few requests either side of half and of 10%."""
    objective = float(target)
    for total in (10_000_000, 100_000_000, 123_456_000):
        allowed = (1 - Fraction(target)) * total
        for border in (Fraction(1, 2), Fraction(1, 10)):
            middle = int(allowed * (1 - border))
            for errors in range(middle - 3, middle + 4):
                left = 1 - Fraction(errors) / allowed
                window = _window(float(total), float(errors))
                share = observed_share(SloType.AVAILABILITY, objective, window)
                want = ProposalRisk.RISKY if left <= Fraction(1, 10) else ProposalRisk.ROOMY if left >= Fraction(1, 2) else ProposalRisk.TIGHT
                said = (target, total, errors, float(left))
                assert enough_to_judge(window, objective), said
                assert risk_of(SloType.AVAILABILITY, objective, 0.999, share, 100.0, 336.0) == want, said
                assert budget_left_words(objective, share) == f"{int(left * 100)}%", said
                assert ("turn the zone red" in availability_note(objective, 0.999, window, NOW)) == (want == ProposalRisk.RISKY), said


def test_a_latency_share_keeps_its_six_places():
    window = SliBucket(
        start=NOW, total=3_000_000.0, errors=0.0, latency_p99_ms=None,
        latency={bucket_index(1.0): 2_999_999.0, bucket_index(10_000.0): 1.0},
    )
    assert observed_share(SloType.LATENCY, 100.0, window) == round(1 - 1 / 3_000_000, 6)


# --- what the read costs ---------------------------------------------------------------------------


async def test_the_counts_read_asks_for_no_histograms(monkeypatch, memory_telemetry_store):
    """Only the counts are used: a p99 worked out over 14 days of histograms would be thrown away."""
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=6, at=_ago(hours=2))
    asked: list[dict] = []
    real = memory_telemetry_store.sli_window

    async def spy(*args, **kwargs):
        asked.append(kwargs)
        return await real(*args, **kwargs)

    monkeypatch.setattr(memory_telemetry_store, "sli_window", spy)
    now = datetime.now(timezone.utc)

    window = (await reads.baseline_counts(get_tenant_id(), [KEY], now))[KEY]
    assert [kwargs.get("with_p99") for kwargs in asked] == [False]
    assert (window.total, window.errors, window.latency_p99_ms) == (1000.0, 6.0, None)

    asked.clear()
    await reads.baseline_windows(get_tenant_id(), [KEY], now)
    assert [kwargs.get("with_latency") for kwargs in asked] == [True]  # latency's read keeps them


def _counting_reads(monkeypatch) -> list[list[str | None]]:
    """The keys of each baseline read the agent makes, of either kind."""
    seen: list[list[str | None]] = []

    def spying_on(real):
        async def spy(tenant_id, keys, now):
            seen.append([key.operation_name for key in keys])
            return await real(tenant_id, keys, now)
        return spy

    for name in ("baseline_counts", "baseline_windows"):
        monkeypatch.setattr(slo_agent_module, name, spying_on(getattr(slo_agent_module, name)))
    return seen


TODAY = {
    "service": SERVICE, "operation": OPERATION, "error_rate": 0.001, "baseline_error_rate": 0.001,
    "latency_p99_ms": 100.0, "baseline_latency_p99_ms": 100.0,
}


def _an_hour_on(agent: SloAgent) -> None:
    looked = agent._no_counts_looked_at[get_tenant_id()]
    for proposal_id in looked:
        looked[proposal_id] -= timedelta(minutes=61)


@pytest.mark.parametrize("fields", [
    {"target": 0.99, "observed_share": 0.994},
    {"target": 300.0, "observed_share": 0.994, "slo_type": SloType.LATENCY},
    {"target": 0.99, "observed_share": None, "target_edited": True},
    {"target": 0.99, "observed_share": None, "status": "snoozed", "snoozed_until": _ago(hours=1)},
])
async def test_a_card_the_recheck_cant_update_reads_nothing(heuristic_slo_agent, monkeypatch, memory_telemetry_store, fields):
    """No target from today's metrics, and a share already or none it's waiting for: nothing it could
    use. Every cycle would be 2,880 reads a day, for each tenant."""
    await _measured_normal()
    fields = dict(fields)
    card = await _saved(fields.pop("target"), made=timedelta(hours=25), operation_name="GET /gone", **fields)
    seen = _counting_reads(monkeypatch)

    for _ in range(3):
        assert await heuristic_slo_agent._decide_rechecks([TODAY]) == []

    assert seen == []
    assert recheck_due(card, datetime.now(timezone.utc))  # due, for when it has traffic again


@pytest.mark.parametrize("today", [[TODAY], [{**TODAY, "operation": "GET /other"}]], ids=["in today's metrics", "not in them"])
async def test_a_card_with_no_counts_is_looked_for_hourly_not_every_cycle(heuristic_slo_agent, monkeypatch, memory_telemetry_store, today):
    await _measured_normal()
    await write_traffic(memory_telemetry_store, SERVICE, "GET /other", requests=1000, at=_ago(hours=1))
    card = await _saved(0.99)
    seen = _counting_reads(monkeypatch)

    for _ in range(3):
        assert await heuristic_slo_agent._decide_rechecks(today) == []
    assert seen == [[OPERATION]]

    # Requests arrive: it's seen at the next look, not sooner.
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=6, at=_ago(hours=2))
    assert await heuristic_slo_agent._decide_rechecks(today) == []
    assert seen == [[OPERATION]]

    _an_hour_on(heuristic_slo_agent)
    [action] = await heuristic_slo_agent._decide_rechecks(today)
    assert seen == [[OPERATION], [OPERATION]]
    [recheck] = action.params["rechecks"]
    assert recheck["proposal_id"] == card.id
    assert recheck["update"]["observed_share"] == pytest.approx(0.994)


async def test_a_new_card_is_looked_at_on_its_first_run_whoever_else_is_waiting(heuristic_slo_agent, monkeypatch, memory_telemetry_store):
    await _measured_normal()
    await _saved(0.99, operation_name="GET /quiet")
    seen = _counting_reads(monkeypatch)
    await heuristic_slo_agent._decide_rechecks([TODAY])

    await _saved(0.99, operation_name="GET /new")
    await heuristic_slo_agent._decide_rechecks([TODAY])

    assert seen == [["GET /quiet"], ["GET /new"]]


async def test_a_card_is_looked_at_again_next_cycle_when_the_store_couldnt_answer(heuristic_slo_agent, monkeypatch, memory_telemetry_store):
    """A proposal made in an outage is filled by the next run: that's no "no counts"."""
    await _measured_normal()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=6, at=_ago(hours=2))
    card = await _saved(0.99)

    async def down(*args, **kwargs):
        raise TelemetryStoreUnavailableError("down")

    with monkeypatch.context() as outage:
        outage.setattr(slo_agent_module, "baseline_counts", down)
        assert await heuristic_slo_agent._decide_rechecks([TODAY]) == []

    [action] = await heuristic_slo_agent._decide_rechecks([TODAY])
    assert action.params["rechecks"][0]["proposal_id"] == card.id
    assert action.params["rechecks"][0]["update"]["observed_share"] == pytest.approx(0.994)


async def test_the_daily_check_isnt_held_back_by_the_hourly_look(heuristic_slo_agent, monkeypatch, memory_telemetry_store):
    """A day old, with today's metrics: it's re-checked whether or not it was just looked for."""
    await _measured_normal()
    card = await _saved(0.99, made=timedelta(hours=25))
    heuristic_slo_agent._no_counts_looked_at[get_tenant_id()] = {card.id: datetime.now(timezone.utc)}
    seen = _counting_reads(monkeypatch)

    [action] = await heuristic_slo_agent._decide_rechecks([TODAY])

    assert seen == [[OPERATION]]
    assert action.params["rechecks"][0]["update"]["observed_share"] is None


async def test_cards_no_longer_waiting_are_forgotten(heuristic_slo_agent, memory_telemetry_store):
    await _measured_normal()
    card = await _saved(0.99)
    await heuristic_slo_agent._decide_rechecks([TODAY])
    assert list(heuristic_slo_agent._no_counts_looked_at[get_tenant_id()]) == [card.id]

    await storage.save_slo_proposal(card.model_copy(update={"status": "rejected"}))
    await _saved(0.99, operation_name="GET /other")
    await heuristic_slo_agent._decide_rechecks([TODAY])

    assert card.id not in heuristic_slo_agent._no_counts_looked_at[get_tenant_id()]


# --- under a day: the chip and the sentence read one span ------------------------------------------


@pytest.mark.parametrize(("since", "words"), [
    (timedelta(hours=23, minutes=40), "the last 23 hours"),
    (timedelta(hours=23, minutes=58), "the last 23 hours"),
])
def test_under_a_day_doesnt_read_as_a_day(since, words):
    window = _window(100_000, 0, NOW - since)
    judged = SloAgent()._with_evidence(
        {"service": SERVICE, "operation": OPERATION, "type": "availability", "target": 0.99, "baseline": 1.0, "reasoning": "r"},
        {"history_start": window.start.isoformat()}, {}, {KEY: window}, NOW,
    )
    assert judged["reasoning"] == f"r 99% leaves 100% of the budget over {words}."
    assert judged["data_hours"] < 24 and judged["risk"] == "provisional" and judged["provisional"]


def test_a_day_of_data_is_a_day():
    assert data_hours(NOW - timedelta(hours=24), NOW) == 24.0
    # Rounded down, so under a day never reaches 24.0: rounded to the nearest 0.0001 h this would be 24.0
    assert data_hours(NOW - timedelta(hours=23, minutes=59, seconds=59, milliseconds=900), NOW) == 23.9999
    assert data_hours(NOW - timedelta(hours=23, minutes=58), NOW) == 23.9666
    assert data_hours(NOW - timedelta(hours=23, minutes=20), NOW) == 23.3333
    window = _window(100_000, 0, NOW - timedelta(hours=24))
    judged = SloAgent()._with_evidence(
        {"service": SERVICE, "operation": OPERATION, "type": "availability", "target": 0.99, "baseline": 1.0, "reasoning": "r"},
        {}, {}, {KEY: window}, NOW,
    )
    assert judged["data_hours"] == 24.0 and judged["risk"] == "roomy" and not judged["provisional"]
    assert judged["reasoning"] == "r 99% leaves 100% of the budget over the last 24 hours."


@pytest.mark.parametrize(("since", "hours", "provisional", "risk"), [
    (timedelta(hours=23, minutes=59, seconds=59, milliseconds=900), 23.9999, True, "provisional"),
    (timedelta(hours=24), 24.0, False, "roomy"),
    (timedelta(hours=24, seconds=1), 24.0002, False, "roomy"),
])
def test_a_card_and_its_recheck_stop_being_provisional_at_a_full_day(since, hours, provisional, risk):
    """The flag and the chip turn where they did with 0.1 h steps, at 24 h, on a new card and on a
    provisional card's re-check."""
    window = _window(100_000, 0, NOW - since)
    judged = SloAgent()._with_evidence(
        {"service": SERVICE, "operation": OPERATION, "type": "availability", "target": 0.99, "baseline": 1.0, "reasoning": "r"},
        {}, {}, {KEY: window}, NOW,
    )
    assert (judged["data_hours"], judged["provisional"], judged["risk"]) == (hours, provisional, risk)
    update = evidence_update(_proposal(0.99, baseline=1.0, provisional=True), window, NOW)
    assert (update["data_hours"], update["provisional"], update["risk"]) == (hours, provisional, risk)


@pytest.mark.parametrize(("since", "hours"), [
    # Under an hour, the minutes it has: 3 minutes was 0.1 h ("6 min"), and 70 s was 0, so no Data row.
    (timedelta(seconds=70), 0.0194),
    (timedelta(minutes=3), 0.05),
    # Exactly 0.1425 h: worked out in floating point it would round down to 0.1424
    (timedelta(minutes=8, seconds=33), 0.1425),
    (timedelta(minutes=59), 0.9833),
    (timedelta(minutes=59, seconds=59, milliseconds=900), 0.9999),  # "59 min", never "1 h"
    # From an hour on, the same 0.0001 h: 0.1 h steps read 5 h 57 min as 6.0, "6 h of traffic".
    (timedelta(hours=1), 1.0),
    (timedelta(hours=1, minutes=2), 1.0333),
    (timedelta(hours=5, minutes=57), 5.95),
    (timedelta(hours=9, minutes=24), 9.4),
    (timedelta(hours=23, minutes=40), 23.6666),
    (timedelta(days=9, hours=23, minutes=57), 239.95),
    (timedelta(days=9, hours=23, minutes=59, seconds=59), 239.9997),
])
def test_minutes_of_data_are_counted_not_rounded_away(since, hours):
    assert data_hours(NOW - since, NOW) == hours


@pytest.mark.parametrize(("since", "hours"), [
    (timedelta(hours=5, minutes=57), 5.95),
    (timedelta(days=9, hours=23, minutes=57), 239.95),
])
def test_a_card_carries_its_hours_of_data_exactly(since, hours):
    """From its share's first request, and from observe()'s start when it has no share."""
    proposal = {"service": SERVICE, "operation": OPERATION, "type": "availability", "target": 0.99, "baseline": 1.0, "reasoning": "r"}
    with_share = SloAgent()._with_evidence(proposal, {}, {}, {KEY: _window(100_000, 0, NOW - since)}, NOW)
    without = SloAgent()._with_evidence(proposal, {"history_start": (NOW - since).isoformat()}, {}, {KEY: _window(0, 0, NOW)}, NOW)
    assert with_share["data_hours"] == without["data_hours"] == hours


@pytest.mark.parametrize(("since", "hours", "words"), [
    # Rounded to the nearest hour or day, the reason said "the last 25 hours" beside "24 h of traffic"
    (timedelta(hours=24, minutes=40), 24.6666, "the last 24 hours"),
    (timedelta(hours=47, minutes=40), 47.6666, "the last 47 hours"),
    (timedelta(days=2, hours=14, minutes=30), 62.5, "the last 2 days"),
    (timedelta(days=9, hours=14), 230.0, "the last 9 days"),
])
def test_a_cards_reason_names_no_more_than_its_hours_of_data(since, hours, words):
    """Its reason's span and its data_hours both run from its share's first request, and both round
    down, so the card never names more than the hours behind it, on a new card or a re-check."""
    window = _window(100_000, 0, NOW - since)
    judged = SloAgent()._with_evidence(
        {"service": SERVICE, "operation": OPERATION, "type": "availability", "target": 0.99, "baseline": 1.0, "reasoning": "r"},
        {}, {}, {KEY: window}, NOW,
    )
    assert (judged["data_hours"], judged["reasoning"]) == (hours, f"r 99% leaves 100% of the budget over {words}.")
    update = evidence_update(_proposal(0.99, baseline=1.0), window, NOW)
    assert update["data_hours"] == hours
    assert update["reasoning"].endswith(f"99% leaves 100% of the budget over {words}.")


def test_a_proposal_in_its_first_minutes_says_less_than_1_hour_and_counts_them():
    """The fresh install's first cards: made 3 minutes after the first request. The sentence names
    the span as the card does, and the hours behind it are those 3 minutes."""
    window = _window(230, 0, NOW - timedelta(minutes=3))
    judged = SloAgent()._with_evidence(
        {"service": SERVICE, "operation": OPERATION, "type": "availability", "target": 0.999, "baseline": 1.0, "reasoning": "r"},
        {"history_start": NOW.replace(minute=0).isoformat()}, {}, {KEY: window}, NOW,
    )
    assert judged["reasoning"] == "r 99.9% leaves 100% of the budget over less than 1 hour, but 230 requests are too few to judge a budget by."
    assert judged["data_hours"] == 0.05
    assert judged["provisional"] and judged["risk"] == "provisional"
    assert strip_floor_note(judged["reasoning"]) == "r"


def test_a_new_proposal_on_23_hours_isnt_roomy():
    """12:20 now, first request 12:59 yesterday: 23.35 h. observe()'s start is that hour's floor, 24.3 h.
    The card's sentence starts at the first request, and its chip does too."""
    now = NOW.replace(minute=20)
    first = (NOW - timedelta(days=1)).replace(minute=59)
    judged = SloAgent()._with_evidence(
        {"service": SERVICE, "operation": OPERATION, "type": "availability", "target": 0.99, "baseline": 1.0, "reasoning": "r"},
        {"history_start": first.replace(minute=0).isoformat()}, {}, {KEY: _window(100_000, 0, first)}, now,
    )
    assert judged["reasoning"] == "r 99% leaves 100% of the budget over the last 23 hours."
    assert judged["data_hours"] == pytest.approx(23.4, abs=0.1)
    assert judged["risk"] == "provisional"


async def test_a_recheck_on_23_hours_isnt_roomy(heuristic_slo_agent, memory_telemetry_store):
    await _measured_normal()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=100_000, at=_ago(hours=23, minutes=20))
    await _saved(0.99, made=timedelta(hours=25))

    [action] = await heuristic_slo_agent._decide_rechecks([{**TODAY, "history_start": _ago(hours=24, minutes=18).isoformat()}])

    update = action.params["rechecks"][0]["update"]
    assert update["data_hours"] == pytest.approx(23.3, abs=0.1)
    assert update["risk"] == "provisional"
    assert update["reasoning"].endswith("leaves 100% of the budget over the last 23 hours.")


def test_with_no_share_the_hours_stay_observes():
    judged = SloAgent()._with_evidence(
        {"service": SERVICE, "operation": OPERATION, "type": "availability", "target": 0.99, "baseline": 1.0, "reasoning": "r"},
        {"history_start": (NOW - timedelta(hours=30)).isoformat()}, {}, {KEY: _window(0, 0, NOW - timedelta(hours=5))}, NOW,
    )
    assert judged["data_hours"] == 30.0


@pytest.mark.parametrize(("requests", "note", "risk"), [
    (499.0, "99% leaves 100% of the budget over the last 14 days, but 499 requests are too few to judge a budget by.", ProposalRisk.TIGHT),
    (500.0, "99% leaves 100% of the budget over the last 14 days.", ProposalRisk.ROOMY),
])
def test_too_few_requests_says_why_the_chip_is_tight(requests, note, risk):
    window = _window(requests, 0)
    assert availability_note(0.99, 0.999, window, NOW) == note
    assert risk_of(SloType.AVAILABILITY, 0.99, 0.999, 1.0, 100.0, 336.0, enough_requests=enough_to_judge(window, 0.99)) == risk
    assert strip_floor_note(f"Based on it. {note}") == "Based on it."
