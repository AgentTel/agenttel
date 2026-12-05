"""A latency proposal leaves half the budget, and says what it rests on.

    baseline bucket, with its histogram (reads.baseline_windows, 14 days)
        ├─▶ threshold_floor ─▶ with_threshold_floor: raised, on either path, new or re-checked
        └─▶ observed_share ──▶ budget_left_at ──▶ risk, "99% under 8 ms (99.30% over the last 14 days)"
"""

from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone

import pytest
from ulid import ULID

from agenttel_server.agents.slo.agent import SloAgent, _with_availability_note, with_threshold_floor
from agenttel_server.agents.slo.benchmarks import heuristic_availability_target, latency_target_ms
from agenttel_server.agents.slo.recheck import recheck_due, recheck_update
from agenttel_server.data.storage import storage
from agenttel_server.models.audit import AuditQuery
from agenttel_server.models.slo import ProposalRisk, SloProposal, SloType, budget_left_rounded_down
from agenttel_server.models.telemetry_store import OperationKey, SliBucket
from agenttel_server.platform.audit_labels import action_label
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.slo.proposals import (
    budget_left_at,
    budget_left_words,
    enough_to_judge,
    hour_met,
    normal_p99,
    observed_share,
    raise_cap,
    ratio_met,
    risk_of,
    span_words,
    strip_floor_note,
    threshold_floor,
    without_verdict,
)
from agenttel_server.platform.slo.reads import baseline_histories, baseline_windows
from agenttel_server.platform.telemetry_store import TelemetryStoreUnavailableError
from agenttel_server.platform.telemetry_store import histogram as hist
from tests.sli_traffic import OPERATION, SERVICE, save_slo, seed_operation, write_traffic

NOW = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)


def _window(samples: list[float]) -> SliBucket:
    buckets: dict[int, float] = {}
    for sample in samples:
        hist.add(buckets, sample)
    return SliBucket(start=NOW - timedelta(days=14), total=float(len(samples)), errors=0.0, latency_p99_ms=None, latency=buckets)


def _hours(p99: float, hours: int = 72) -> list[dict[str, object]]:
    return [{"latency_p99_ms": p99}] * hours


def _ago(**delta) -> datetime:
    return datetime.now(timezone.utc) - timedelta(**delta)


def _shapes() -> dict[str, list[float]]:
    rng = random.Random(7)
    return {
        "lognormal 0.5, the traffic generator's": [rng.lognormvariate(0, 0.5) for _ in range(50_000)],
        "lognormal 1": [rng.lognormvariate(0, 1) for _ in range(50_000)],
        "pareto 2": [rng.paretovariate(2) for _ in range(50_000)],
        "uniform": [rng.uniform(1, 500) for _ in range(50_000)],
        "fast with a far tail": [5.0] * 49_000 + [5000.0] * 1000,
        "one value": [120.0] * 1000,
        "sub-millisecond": [rng.lognormvariate(-2, 0.5) for _ in range(50_000)],
    }


SHAPES = _shapes()


@pytest.mark.parametrize("objective", [0.9, 0.95, 0.99, 0.995, 0.999])
@pytest.mark.parametrize("shape", SHAPES, ids=str)
def test_the_floor_leaves_at_least_half_the_budget_on_any_tail(shape, objective):
    window = _window(SHAPES[shape])
    floor = threshold_floor(window, objective)
    threshold = latency_target_ms(floor)  # what the agent proposes: rounded up
    left = budget_left_at(objective, observed_share(SloType.LATENCY, threshold, window))
    assert left >= 0.5 - 1e-6, (threshold, left)


@pytest.mark.parametrize(("headroom", "raised"), [(1.10, True), (1.35, False)])
def test_p99_with_headroom_is_raised_only_when_it_has_to_be(headroom, raised):
    window = _window(SHAPES["lognormal 0.5, the traffic generator's"])
    p99 = hist.quantile(window.latency, 0.99)
    target = latency_target_ms(p99 * headroom)
    proposal = {"type": "latency", "target": target, "baseline": p99, "headroom_pct": 10.0, "reasoning": "Better than industry good."}

    floored = with_threshold_floor(proposal, window, _hours(p99), NOW)

    assert (floored["target"] > target) is raised
    if raised:
        assert floored["reasoning"].endswith("to leave at least half the budget over the last 14 days.")
        assert "Better than industry" not in floored["reasoning"]  # that was about the threshold it discarded
        assert floored["headroom_pct"] == pytest.approx((floored["target"] / p99 - 1) * 100, abs=0.1)
    else:
        assert floored == proposal


@pytest.mark.parametrize("shape", ["lognormal 0.5, the traffic generator's", "lognormal 1", "pareto 2", "sub-millisecond"])
def test_ordinary_tails_still_rise_within_the_cap(shape):
    window = _window(SHAPES[shape])
    p99 = hist.quantile(window.latency, 0.99)
    target = latency_target_ms(p99 * 1.02)
    floored = with_threshold_floor({"type": "latency", "target": target, "baseline": p99, "reasoning": "r"}, window, _hours(p99), NOW)
    assert floored["target"] > target
    assert floored["target"] <= 2 * p99
    assert budget_left_at(0.99, observed_share(SloType.LATENCY, floored["target"], window)) >= 0.5 - 1e-6


def _bimodal(share: float, slow_ms: float, total: int = 100_000) -> SliBucket:
    return _window([100.0] * int(total * (1 - share)) + [slow_ms] * int(total * share))


@pytest.mark.parametrize(("slow_ms", "share", "words"), [
    (800.0, 0.008, "0.8% of requests over the last 14 days take about 800 ms, so 200 ms leaves 20% of the budget."),
    (30_000.0, 0.006, "0.6% of requests over the last 14 days take about 30000 ms, so 200 ms leaves 40% of the budget."),
])
def test_past_the_cap_it_rises_as_far_as_the_cap_and_says_what_happened(slow_ms, share, words):
    proposal = {"type": "latency", "target": 110.0, "baseline": 100.0, "headroom_pct": 10.0, "reasoning": "Better than industry good."}

    kept = with_threshold_floor(proposal, _bimodal(share, slow_ms), _hours(100.0), NOW)

    assert kept["target"] == 200.0
    assert "Better than industry" not in kept["reasoning"]
    assert kept["reasoning"] == (
        f"Latency SLO based on normal p99 of 100 ms. Raised from 110 ms to 200 ms, as far as the cap allows. {words} "
        "Raising it far enough to leave half would mean the SLO no longer sees those requests."
    )
    # And a person's edit takes it away: it was about the threshold the agent had.
    assert strip_floor_note(kept["reasoning"]) == "Latency SLO based on normal p99 of 100 ms."


def test_a_wide_slow_mode_isnt_said_to_go_unseen():
    """Most of a wide mode is over the floor too: a raise to it would still count them."""
    rng = random.Random(3)
    window = _window([rng.lognormvariate(4.5, 0.2) for _ in range(99_200)] + [rng.lognormvariate(6.7, 1.0) for _ in range(800)])
    p99 = hist.quantile(window.latency, 0.99)
    kept = with_threshold_floor({"type": "latency", "target": 172.0, "baseline": p99, "reasoning": "r"}, window, _hours(114.0), NOW)

    assert kept["target"] == latency_target_ms(228.0)
    assert "no longer sees" not in kept["reasoning"]
    assert kept["reasoning"] == (
        "Latency SLO based on normal p99 of 114 ms. Raised from 172 ms to 228 ms, as far as the cap allows. "
        "0.7% of requests over the last 14 days take about 870 ms, so 228 ms leaves 30% of the budget. "
        "Leaving half would take about 520 ms, over twice the normal p99 of 114 ms, so it isn't raised that far."
    )
    assert strip_floor_note(kept["reasoning"]) == "Latency SLO based on normal p99 of 114 ms."


def test_a_threshold_already_over_the_cap_comes_down_to_it_and_says_so():
    """Whoever wrote it: an outage or a slow tail past twice the normal p99 doesn't become the promise."""
    kept = with_threshold_floor(
        {"type": "latency", "target": 300.0, "baseline": 100.0, "reasoning": "r"}, _bimodal(0.008, 800.0), _hours(100.0), NOW,
    )
    assert kept["target"] == 200.0 and "Raised from" not in kept["reasoning"]
    assert "so 200 ms leaves 20% of the budget." in kept["reasoning"]

    # With nothing over the floor to raise it to, or no histogram at all, it still comes down, and says so.
    for window in (_bimodal(0.003, 150.0), None):
        lowered = with_threshold_floor({"type": "latency", "target": 300.0, "baseline": 100.0, "reasoning": "r"}, window, _hours(100.0), NOW)
        assert lowered["target"] == 200.0 and "at_cap" not in lowered
        assert lowered["reasoning"] == "Latency SLO based on normal p99 of 100 ms. Lowered from 300 ms to 200 ms, twice the normal p99."


def test_a_long_slowdown_doesnt_read_as_normal_with_a_baseline_known():
    """8 days of a 14-day history at 909 ms: the median has moved, the SDK's baseline hasn't."""
    hours = _hours(909.0, hours=192) + _hours(90.0, hours=144)
    assert normal_p99(hours) == 909.0
    assert normal_p99(hours, 90.0) == 90.0
    window = _bimodal(0.57, 909.0)
    kept = with_threshold_floor({"type": "latency", "target": 135.0, "baseline": 90.0, "reasoning": "r"}, window, hours, NOW, known_baseline=90.0)
    assert kept["target"] == 180.0
    assert kept["reasoning"].startswith("Latency SLO based on normal p99 of 90 ms. Raised from 135 ms to 180 ms, as far as the cap allows.")


@pytest.mark.parametrize("note", [
    "Raised from 1.27 ms to 2.54 ms, as far as the cap allows. 0.8% of requests over the last 3 days take about 8.5 ms, "
    "so 2.54 ms leaves 20% of the budget. Raising it far enough to leave half would mean the SLO no longer sees those requests.",
    "0.8% of requests over the last 12 days take about 8.9 ms, so 1.72 ms leaves 23% of the budget. "
    "Leaving half would take about 6.3 ms, over twice the normal p99 of 1.14 ms, so it isn't raised that far.",
    "Only 152 requests over the last 12 days, so 99.5% allows 0.8 slow ones. That's too few to judge a budget by, so the threshold isn't raised.",
    "Raised from 0.33 ms to 0.45 ms to leave at least half the budget over the last 9 hours.",
    "99.45% leaves 9% of the budget at the normal 99.50%, so staying at that rate would turn the zone red.",
    "99% leaves 40% of the budget over the last 14 days.",
    "99.45% leaves 9% of the budget over the last 9 days, so staying at that rate would turn the zone red.",
    "99.5% leaves 100% of the budget over the last 1 hour.",
    "99.5% leaves 100% of the budget over less than 1 hour.",
    "Raised from 0.33 ms to 0.45 ms to leave at least half the budget over less than 1 hour.",
    "99.9% leaves 100% of the budget over less than 1 hour, but 230 requests are too few to judge a budget by.",
    "99.09% leaves 9% of the budget over less than 1 hour, so staying at that rate would turn the zone red.",
])
def test_a_persons_edit_takes_the_note_away_whatever_its_decimals(note):
    assert strip_floor_note(f"Based on what it saw. {note}") == "Based on what it saw."


@pytest.mark.parametrize(("share", "left"), [(0.99104, 0.10), (0.99096, 0.09), (0.99496, 0.49), (0.992, 0.2), (0.995, 0.5), (0.98, 0.0), (1.0, 1.0)])
def test_budget_left_rounds_down_on_the_card_and_in_the_reason(share, left):
    proposal = SloProposal(
        id="p", agent_id="a", service_name=SERVICE, operation_name=OPERATION, slo_type=SloType.LATENCY, proposed_target=100.0,
        reasoning="r", observed_baseline=90.0, headroom_pct=10.0, observed_share=share,
    )
    assert proposal.observed_budget_left == left
    assert budget_left_words(0.99, share) == f"{left * 100:.0f}%"


def test_availability_says_why_its_risky_at_10_percent_or_under():
    noted = _with_availability_note({"type": "availability", "target": 0.9945, "reasoning": "From the baseline."}, 0.995)
    assert noted["reasoning"] == "From the baseline. 99.45% leaves 9% of the budget at the normal 99.50%, so staying at that rate would turn the zone red."
    assert budget_left_rounded_down(0.995, 0.9945) == 0.09
    roomy = {"type": "availability", "target": 0.99, "reasoning": "r"}
    assert _with_availability_note(roomy, 0.995) == roomy


def test_the_normal_p99_is_the_median_of_the_hours_so_an_outage_doesnt_move_it():
    hours = _hours(100.0, hours=330) + _hours(30_000.0, hours=2)
    assert normal_p99(hours) == 100.0
    assert raise_cap(hours) == 200.0
    assert raise_cap([]) is None


def test_fewer_than_5_hours_are_no_normal_without_a_baseline():
    """A median of a few hours is a slow start's as easily as the normal: none, and no cap, until 5 hours
    have a p99, or a baseline stands in (test_slo_latency_first_hours)."""
    slow_start = _hours(602.0, hours=1)
    assert normal_p99(slow_start) is None and raise_cap(slow_start) is None
    assert normal_p99(slow_start + _hours(100.0, hours=3)) is None
    assert normal_p99(slow_start + _hours(100.0, hours=4)) == 100.0
    assert normal_p99(slow_start + [{"latency_p99_ms": 0.0}] * 4) is None  # hours without a p99 don't count
    assert normal_p99(slow_start, 100.0) == 100.0 and raise_cap(slow_start, 100.0) == 200.0
    assert normal_p99([], 100.0) == 100.0


def test_every_hour_with_a_p99_counts():
    """A slow first 60 minutes from :30 is 2 readings, all of one clock hour and half the next, so it can
    be the median of 4 and can't be of 5. A first hour that's part of one counts, and so does an hour
    days before, such as a smoke test's. With a baseline the median is of every hour, as before."""
    straddle = _hours(602.0, hours=2) + _hours(100.0, hours=3)
    assert normal_p99(straddle[:4]) is None
    assert normal_p99(straddle) == 100.0 and raise_cap(straddle) == 200.0
    smoke_test = _hours(100.0, hours=1)
    assert normal_p99(smoke_test + straddle[:3]) is None
    assert normal_p99(smoke_test + straddle[:4]) == 100.0
    assert normal_p99(_hours(50.0, hours=1) + _hours(100.0, hours=1), 100.0) == 75.0


def test_nothing_to_read_normal_from_means_no_raise():
    window = _window([100.0] * 9900 + [150.0] * 100)
    kept = with_threshold_floor({"type": "latency", "target": 105.0, "baseline": 0.0, "reasoning": "r"}, window, [], NOW)
    assert kept["target"] == 105.0


def test_too_few_requests_are_not_raised_and_never_roomy():
    """2 slow spans on 152 requests moved a threshold from 0.33 ms to 998 ms."""
    window = _window([0.3] * 150 + [998.0] * 2)
    proposal = {"type": "latency", "target": 0.33, "baseline": 0.3, "reasoning": "From the baseline."}

    kept = with_threshold_floor(proposal, window, _hours(0.3), NOW)

    assert kept["target"] == 0.33
    assert kept["reasoning"] == (
        "From the baseline. Only 152 requests over the last 14 days, so 99% allows 1.5 slow ones. "
        "That's too few to judge a budget by, so the threshold isn't raised."
    )
    assert strip_floor_note(kept["reasoning"]) == "From the baseline."
    assert not enough_to_judge(window, 0.99)
    assert risk_of(SloType.LATENCY, 0.99, None, 1.0, 100.0, 72.0, enough_requests=False) == ProposalRisk.TIGHT
    assert enough_to_judge(_window([1.0] * 500), 0.99)


def test_a_raises_sentence_goes_too():
    assert strip_floor_note(
        "Latency SLO based on normal p99 of 100 ms. Raised from 1.27 ms to 12.5 ms to leave at least half the budget over the last 9 hours.",
    ) == "Latency SLO based on normal p99 of 100 ms."


def test_span_words():
    assert span_words(NOW - timedelta(days=14), NOW) == "the last 14 days"
    assert span_words(NOW - timedelta(days=3), NOW) == "the last 3 days"
    assert span_words(NOW - timedelta(hours=9), NOW) == "the last 9 hours"
    assert span_words(NOW - timedelta(minutes=20), NOW) == "less than 1 hour"


@pytest.mark.parametrize(("since", "words"), [
    # Under a day, whole hours held: 23.9 h is no day.
    (timedelta(hours=23, minutes=59), "the last 23 hours"),
    (timedelta(hours=23, minutes=40), "the last 23 hours"),
    (timedelta(hours=9, minutes=50), "the last 9 hours"),
    (timedelta(hours=1, minutes=50), "the last 1 hour"),
    (timedelta(hours=1), "the last 1 hour"),
    (timedelta(hours=2), "the last 2 hours"),
    # Under an hour, as the SLO page says it: minutes are never "the last 1 hour".
    (timedelta(minutes=59, seconds=59), "less than 1 hour"),
    (timedelta(minutes=3), "less than 1 hour"),
    (timedelta(seconds=70), "less than 1 hour"),
    (timedelta(0), "less than 1 hour"),
    # From a day on, rounded down too, as the card's Data row is: 24 h 40 min was "the last 25 hours"
    # beside "24 h of traffic", and 2 d 14 h 30 min "the last 3 days" beside "2 d 14 h".
    (timedelta(hours=24), "the last 24 hours"),
    (timedelta(hours=24, minutes=40), "the last 24 hours"),
    (timedelta(hours=30, minutes=40), "the last 30 hours"),
    (timedelta(hours=47, minutes=50), "the last 47 hours"),
    (timedelta(hours=47, minutes=59, seconds=59), "the last 47 hours"),
    (timedelta(hours=48), "the last 2 days"),
    (timedelta(days=2, hours=14, minutes=30), "the last 2 days"),
    (timedelta(days=9, hours=11), "the last 9 days"),
    (timedelta(days=9, hours=13), "the last 9 days"),
    (timedelta(days=9, hours=23, minutes=59, seconds=59), "the last 9 days"),
    (timedelta(days=10), "the last 10 days"),
])
def test_span_words_says_no_more_than_it_has(since, words):
    assert span_words(NOW - since, NOW) == words


def test_latencys_sentences_name_no_more_span_than_they_have():
    """Latency's note is written by the same words, rounded down at every unit."""
    proposal = {"type": "latency", "target": 1.0, "baseline": 1.0, "reasoning": "r"}
    fast = _window([5.0] * 50_000)
    raised = with_threshold_floor(proposal, fast.model_copy(update={"start": NOW - timedelta(days=14)}), _hours(5.0), NOW)
    assert raised["reasoning"].endswith("to leave at least half the budget over the last 14 days.")
    raised = with_threshold_floor(proposal, fast.model_copy(update={"start": NOW - timedelta(hours=30, minutes=40)}), _hours(5.0), NOW)
    assert raised["reasoning"].endswith("to leave at least half the budget over the last 30 hours.")
    raised = with_threshold_floor(proposal, fast.model_copy(update={"start": NOW - timedelta(hours=23, minutes=40)}), _hours(5.0), NOW)
    assert raised["reasoning"].endswith("to leave at least half the budget over the last 23 hours.")
    few = with_threshold_floor(proposal, _window([5.0] * 152).model_copy(update={"start": NOW - timedelta(days=12)}), _hours(5.0), NOW)
    assert "Only 152 requests over the last 12 days, so 99% allows 1.5 slow ones." in few["reasoning"]


@pytest.mark.parametrize("proposal", [
    {"type": "availability", "target": 0.999, "baseline": 0.9995, "reasoning": "r"},
])
def test_availability_has_no_floor(proposal):
    assert with_threshold_floor(proposal, _window([100.0] * 10), _hours(100.0), NOW) == proposal


def test_no_histogram_no_floor_and_no_share():
    proposal = {"type": "latency", "target": 100.0, "baseline": 80.0, "reasoning": "r"}
    assert with_threshold_floor(proposal, None, _hours(80.0), NOW) == proposal
    empty = SliBucket(start=NOW, total=0.0, errors=0.0, latency_p99_ms=None, latency={})
    assert with_threshold_floor(proposal, empty, _hours(80.0), NOW) == proposal
    assert observed_share(SloType.LATENCY, 100.0, None) is None
    assert observed_share(SloType.LATENCY, 100.0, empty) is None
    assert observed_share(SloType.AVAILABILITY, 0.999, None) is None
    assert observed_share(SloType.AVAILABILITY, 0.999, empty) is None


def test_the_share_uses_the_budgets_rule_at_the_threshold():
    window = _window([100.0] * 99 + [900.0])
    assert observed_share(SloType.LATENCY, 100.0, window) == 0.99  # the bucket holding it counts as under
    assert observed_share(SloType.LATENCY, 1000.0, window) == 1.0
    assert observed_share(SloType.LATENCY, 50.0, window) == 0.0


def test_hour_met_compares_buckets():
    # A p99 in the threshold's bucket reports its middle, which can read just over the threshold.
    threshold = 300.0
    p99 = hist.bucket_value(hist.bucket_index(threshold))
    assert p99 > threshold
    assert hour_met(SloType.LATENCY, threshold, {"latency_p99_ms": p99}) is True
    above = hist.bucket_value(hist.bucket_index(threshold) + 1)
    assert hour_met(SloType.LATENCY, threshold, {"latency_p99_ms": above}) is False
    assert hour_met(SloType.LATENCY, threshold, {"latency_p99_ms": 0}) is None
    assert hour_met(SloType.AVAILABILITY, 0.999, {"error_rate": 0.001}) is True
    assert hour_met(SloType.AVAILABILITY, 0.999, {"error_rate": 0.00101}) is False


def test_ratio_met_at_the_objective():
    assert ratio_met(0.01, 0.99) is True
    assert ratio_met(0.0101, 0.99) is False


# --- Through the agent ------------------------------------------------------------------------------


async def _heavy_tail(store, slow: float = 0.008, slow_ms: float = 800.0) -> None:
    """Hours of traffic where 0.8% of requests are slow: each hour's p99 is the fast mode's, and
    a threshold near it would leave little of a 1% budget."""
    for h in range(1, 72):
        at = _ago(hours=h, minutes=1)
        await write_traffic(store, SERVICE, OPERATION, requests=1000 * (1 - slow), latency_ms=100.0, at=at)
        await write_traffic(store, SERVICE, OPERATION, requests=1000 * slow, latency_ms=slow_ms, at=at)


async def _operation() -> None:
    """An operation with a server baseline, so the SLO agent proposes for it."""
    await seed_operation(history=False)
    await storage.record_metrics(SERVICE, OPERATION, {
        "error_rate": 0.001, "baseline_error_rate": 0.001, "latency_p99_ms": 100.0, "baseline_latency_p99_ms": 100.0,
        "throughput_rpm": 600.0,
    })


async def _latency_proposal() -> SloProposal:
    pending = await storage.list_slo_proposals("pending")
    [proposal] = [p for p in pending if p.slo_type == SloType.LATENCY and p.operation_name == OPERATION]
    return proposal


async def test_a_new_proposal_is_raised_within_the_cap_and_serves_its_share(heuristic_slo_agent, memory_telemetry_store, client):
    await _operation()
    await _heavy_tail(memory_telemetry_store, slow_ms=150.0)

    await heuristic_slo_agent.run_cycle()

    proposal = await _latency_proposal()
    assert 145.0 < proposal.proposed_target <= 200.0  # the slow bucket's middle, rounded up, under 2 x 100 ms
    assert proposal.observed_share == 1.0
    assert proposal.observed_share_days == 14
    assert proposal.observed_share_from is not None
    assert "Raised from" in proposal.reasoning and "industry" not in proposal.reasoning

    served = (await client.get("/api/slos/proposals", params={"status": "pending"})).json()["data"]
    [row] = [p for p in served if p["id"] == proposal.id]
    assert row["observed_share"] == 1.0 and row["observed_share_days"] == 14 and row["observed_share_from"]
    assert row["objective"] == 0.99


async def test_a_gap_stops_at_the_cap_with_its_real_figures(heuristic_slo_agent, memory_telemetry_store):
    """0.8% at 800 ms, normal p99 100 ms: 799 ms would be nearly 8 x normal, so it stops at 200."""
    await _operation()
    await _heavy_tail(memory_telemetry_store)

    await heuristic_slo_agent.run_cycle()

    proposal = await _latency_proposal()
    assert proposal.proposed_target == 200.0
    assert proposal.observed_share == pytest.approx(0.992)
    assert proposal.risk == ProposalRisk.TIGHT
    assert proposal.observed_budget_left == 0.2
    # Its traffic begins 71 h 1 min ago: "the last 2 days", rounded down as the card's Data row is
    assert "0.8% of requests over the last 2 days take about 800 ms, so 200 ms leaves 20% of the budget." in proposal.reasoning
    assert proposal.reasoning.endswith("the SLO no longer sees those requests.")


async def test_no_new_proposal_that_leaves_nothing_even_at_the_cap_and_it_says_so(heuristic_slo_agent, memory_telemetry_store):
    """An SLO has to be possible to meet under normal circumstances. A person can see why there's none."""
    await _operation()
    await _heavy_tail(memory_telemetry_store, slow=0.02)

    await heuristic_slo_agent.run_cycle()

    pending = await storage.list_slo_proposals("pending")
    assert [p for p in pending if p.slo_type == SloType.LATENCY] == []
    rows = (await storage.query_audit_entries(AuditQuery(action_types=("skip_slo_proposal",)), limit=5)).entries
    [row] = rows
    assert row.description == (
        f"No latency SLO proposed for {OPERATION} on {SERVICE}: 2.0% of requests over the last 2 days take about 800 ms, "
        "so 200 ms leaves 0% of the budget. It'll be looked at again as those requests leave the last 14 days."
    )
    assert action_label("skip_slo_proposal") == "Skipped proposing an SLO"

    # Once a week, not every cycle.
    await heuristic_slo_agent.run_cycle()
    assert len((await storage.query_audit_entries(AuditQuery(action_types=("skip_slo_proposal",)), limit=5)).entries) == 1


async def test_a_pending_one_falling_to_nothing_stays_risky_with_an_honest_reason(heuristic_slo_agent, memory_telemetry_store):
    await _operation()
    await _heavy_tail(memory_telemetry_store, slow=0.02)
    proposal = await _pending(110.0)

    await heuristic_slo_agent.run_cycle()

    stored = await storage.get_slo_proposal(proposal.id)
    assert stored.status == "pending" and stored.risk == ProposalRisk.RISKY
    assert stored.proposed_target == 200.0
    assert "leaves 0% of the budget" in stored.reasoning


async def test_a_quiet_proposals_card_gets_its_figure_from_the_stores_history(heuristic_slo_agent, memory_telemetry_store):
    """No traffic in today's metrics: nothing new to propose, but the card shouldn't stay empty."""
    await _operation()
    quiet = "GET /quiet"
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, latency_ms=80.0, at=_ago(hours=1))
    await write_traffic(memory_telemetry_store, SERVICE, quiet, requests=1000, latency_ms=0.3, at=_ago(days=3))
    proposal = SloProposal(
        id=str(ULID()), agent_id="slo-agent", service_name=SERVICE, operation_name=quiet, slo_type=SloType.LATENCY,
        proposed_target=0.5, observed_baseline=0.3, headroom_pct=60.0, data_hours=3.0, provisional=True,
        reasoning="P99=0.29817034202517106ms. Latency target 0ms is better than industry good. Rests on a short sample.",
        rechecked_at=_ago(hours=1),
    )
    await storage.save_slo_proposal(proposal)

    await heuristic_slo_agent.run_cycle()

    stored = await storage.get_slo_proposal(proposal.id)
    assert stored.observed_share == 1.0 and stored.proposed_target == 0.5
    assert stored.provisional is False and stored.data_hours > 24
    assert "0.29817" not in stored.reasoning and "0ms" not in stored.reasoning
    # A second cycle has nothing to do.
    assert not recheck_due(stored, _ago())


async def test_an_outage_doesnt_become_the_threshold(heuristic_slo_agent, memory_telemetry_store):
    await _operation()
    await _heavy_tail(memory_telemetry_store, slow=0.0)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=430, latency_ms=30_000.0, at=_ago(hours=30))

    await heuristic_slo_agent.run_cycle()

    proposal = await _latency_proposal()
    assert proposal.proposed_target <= 200.0
    assert proposal.risk != ProposalRisk.ROOMY


async def test_a_new_proposal_with_nothing_to_raise_serves_its_share(heuristic_slo_agent, memory_telemetry_store):
    await _operation()
    for h in range(1, 72):
        await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, latency_ms=80.0, at=_ago(hours=h, minutes=1))

    await heuristic_slo_agent.run_cycle()

    proposal = await _latency_proposal()
    assert proposal.observed_share == 1.0
    assert "Raised to" not in proposal.reasoning
    assert proposal.risk == ProposalRisk.ROOMY


async def _pending(target: float, **fields: object) -> SloProposal:
    proposal = SloProposal(
        id=str(ULID()), agent_id="slo-agent", service_name=SERVICE, operation_name=OPERATION, slo_type=SloType.LATENCY,
        proposed_target=target, reasoning="r", observed_baseline=100.0, headroom_pct=10.0, data_hours=72.0,
        created_at=_ago(days=4), **fields,
    )
    await storage.save_slo_proposal(proposal)
    return proposal


async def test_the_daily_recheck_raises_the_threshold_and_refreshes_the_share(heuristic_slo_agent, memory_telemetry_store):
    await seed_operation(history=False)
    await _heavy_tail(memory_telemetry_store, slow_ms=150.0)
    proposal = await _pending(102.0)

    await heuristic_slo_agent.run_cycle()

    stored = await storage.get_slo_proposal(proposal.id)
    assert 145.0 < stored.proposed_target <= 200.0
    assert stored.previous_target == 102.0
    assert stored.observed_share == 1.0
    assert stored.observed_share_days == 14


async def test_the_recheck_keeps_a_persons_target_and_says_how_it_fares(heuristic_slo_agent, memory_telemetry_store):
    await seed_operation(history=False)
    await _heavy_tail(memory_telemetry_store)
    proposal = await _pending(110.0, target_edited=True)

    await heuristic_slo_agent.run_cycle()

    stored = await storage.get_slo_proposal(proposal.id)
    assert stored.proposed_target == 110.0
    assert stored.observed_share == pytest.approx(0.992)  # 20% of the budget left: not roomy
    assert stored.risk != ProposalRisk.ROOMY


def test_recheck_update_serves_the_share_it_read():
    proposal = SloProposal(
        id="p", agent_id="a", service_name=SERVICE, operation_name=OPERATION, slo_type=SloType.LATENCY, proposed_target=100.0,
        reasoning="r", observed_baseline=90.0, headroom_pct=10.0,
    )
    window = _window([100.0] * 997 + [900.0] * 3)
    update = recheck_update(
        proposal, {"target": 100.0, "baseline": 90.0, "headroom_pct": 10.0, "reasoning": "r"},
        [{"latency_p99_ms": 90.0, "timestamp": NOW.isoformat()}], 48.0, False, NOW, window,
    )
    assert update["observed_share"] == 0.997
    assert update["observed_share_from"] == window.start.isoformat()
    assert update["observed_share_days"] == 14
    assert update["risk"] == ProposalRisk.ROOMY.value  # 0.3% of a 1% budget

    none = recheck_update(
        proposal, {"target": 100.0, "baseline": 90.0, "headroom_pct": 10.0, "reasoning": "r"},
        [{"latency_p99_ms": 90.0, "timestamp": NOW.isoformat()}], 48.0, False, NOW, None,
    )
    assert none["observed_share"] is None and none["observed_share_from"] is None
    assert none["risk"] == ProposalRisk.TIGHT.value  # no share: can't call it roomy


async def test_a_store_that_cant_answer_holds_a_latency_proposal(heuristic_slo_agent, memory_telemetry_store, monkeypatch):
    from agenttel_server.agents.slo import agent as agent_module

    async def down(*args: object, **kwargs: object) -> dict:
        raise TelemetryStoreUnavailableError("down")

    await _operation()
    await _heavy_tail(memory_telemetry_store)
    monkeypatch.setattr(agent_module, "baseline_windows", down)

    await heuristic_slo_agent.run_cycle()

    assert [p for p in await storage.list_slo_proposals("pending") if p.slo_type == SloType.LATENCY] == []


async def test_baseline_windows_are_14_days_with_histograms(memory_telemetry_store):
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=10, latency_ms=100.0, at=_ago(days=13))
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=10, latency_ms=100.0, at=_ago(days=15))
    key = OperationKey(SERVICE, OPERATION)
    window = (await baseline_windows(get_tenant_id(), [key], _ago()))[key]
    assert window.total == 10.0 and window.latency


# --- A person's edit --------------------------------------------------------------------------------


async def test_patching_a_proposal_takes_an_objective_and_refreshes_the_share(client, memory_telemetry_store):
    await _heavy_tail(memory_telemetry_store)
    proposal = await _pending(110.0)

    response = await client.patch(f"/api/slos/proposals/{proposal.id}", json={"proposed_target": 110.0, "objective": 0.95})

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert (data["objective"], data["statement_short"]) == (0.95, "95% under 110 ms")
    assert data["observed_share"] == pytest.approx(0.992)
    assert data["target_edited"] is True
    assert data["risk"] == "roomy" or data["risk"] == "tight"
    stored = await storage.get_slo_proposal(proposal.id)
    assert stored.latency_objective == 0.95


async def test_patching_an_availability_proposal_refuses_an_objective(client, memory_telemetry_store):
    proposal = SloProposal(
        id=str(ULID()), agent_id="a", service_name=SERVICE, operation_name=OPERATION, slo_type=SloType.AVAILABILITY,
        proposed_target=0.999, reasoning="r", observed_baseline=0.9995, headroom_pct=0.1,
    )
    await storage.save_slo_proposal(proposal)
    response = await client.patch(f"/api/slos/proposals/{proposal.id}", json={"proposed_target": 0.999, "objective": 0.99})
    assert response.status_code == 422


@pytest.mark.parametrize("objective", [0.5, 0.9999, 99.0])
async def test_an_objective_out_of_range_is_a_422(client, memory_telemetry_store, objective):
    proposal = await _pending(110.0)
    response = await client.patch(f"/api/slos/proposals/{proposal.id}", json={"proposed_target": 110.0, "objective": objective})
    assert response.status_code == 422
    assert (await storage.get_slo_proposal(proposal.id)).latency_objective == 0.99


async def test_accepting_with_an_objective_keeps_it_on_the_slo(client, memory_telemetry_store):
    proposal = await _pending(110.0)

    response = await client.post(f"/api/slos/proposals/{proposal.id}/accept", json={"objective": 0.995})

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert (data["target"], data["objective"]) == (110.0, 0.995)
    assert (await storage.get_slo_proposal(proposal.id)).latency_objective == 0.995
    assert (await storage.get_slo(data["id"])).latency_objective == 0.995


async def test_an_objective_patched_earlier_reaches_the_slo(client, memory_telemetry_store):
    proposal = await _pending(110.0)
    await client.patch(f"/api/slos/proposals/{proposal.id}", json={"proposed_target": 120.0, "objective": 0.95})

    response = await client.post(f"/api/slos/proposals/{proposal.id}/accept")

    data = response.json()["data"]
    assert (data["target"], data["objective"], data["statement"]) == (120.0, 0.95, "95% of requests under 120 ms")


# --- The re-check -----------------------------------------------------------------------------------


async def test_a_proposal_with_no_share_is_checked_on_the_first_run(heuristic_slo_agent, memory_telemetry_store):
    """Made under the old rule, checked an hour ago: its card has no figure, and it's still due."""
    await _operation()
    for h in range(1, 72):
        await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, latency_ms=80.0, at=_ago(hours=h, minutes=1))
    proposal = await _pending(110.0, rechecked_at=_ago(hours=1))
    assert recheck_due(proposal, _ago())

    await heuristic_slo_agent.run_cycle()

    stored = await storage.get_slo_proposal(proposal.id)
    assert stored.observed_share == 1.0 and stored.rechecked_at > proposal.rechecked_at
    # With a share, or a person's own target, it waits its day again.
    assert not recheck_due(stored, _ago())
    assert not recheck_due((await _pending(110.0, target_edited=True, rechecked_at=_ago(hours=1))), _ago())


async def test_a_store_failure_on_a_recheck_leaves_the_proposal_and_tries_again(heuristic_slo_agent, memory_telemetry_store, monkeypatch):
    from agenttel_server.agents.slo import agent as agent_module

    async def down(*args: object, **kwargs: object) -> dict:
        raise TelemetryStoreUnavailableError("down")

    await _operation()
    await _heavy_tail(memory_telemetry_store)
    proposal = await _pending(
        500.0, observed_share=0.999, observed_share_days=14, rechecked_at=_ago(days=2), risk=ProposalRisk.ROOMY,
    )
    monkeypatch.setattr(agent_module, "baseline_windows", down)

    await heuristic_slo_agent.run_cycle()

    stored = await storage.get_slo_proposal(proposal.id)
    assert (stored.proposed_target, stored.observed_share, stored.risk) == (500.0, 0.999, ProposalRisk.ROOMY)
    assert stored.rechecked_at == proposal.rechecked_at
    assert recheck_due(stored, _ago())  # so the next cycle retries


async def test_the_share_says_when_its_traffic_began(memory_telemetry_store):
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=10, latency_ms=100.0, at=_ago(days=3))
    key = OperationKey(SERVICE, OPERATION)
    window = (await baseline_windows(get_tenant_id(), [key], _ago()))[key]
    assert _ago(days=3, minutes=2) < window.start < _ago(days=2, hours=23)


# --- Saved SLOs: advice from the budget -------------------------------------------------------------


async def _shift(agent, store, direction: str, target: float, *, slow: float = 0.0) -> list:
    """Hours of traffic at 100 ms with this share at 800 ms, a saved SLO, and a p99 shift."""
    await _operation()
    for h in range(1, 48):
        at = _ago(hours=h, minutes=1)
        await write_traffic(store, SERVICE, OPERATION, requests=1000 * (1 - slow), latency_ms=100.0, at=at)
        if slow:
            await write_traffic(store, SERVICE, OPERATION, requests=1000 * slow, latency_ms=800.0, at=at)
    await save_slo(SloType.LATENCY, target)
    return await agent._decide_target_adjustments([{
        "service": SERVICE, "operation": OPERATION, "metric": "latency_p99_ms", "direction": direction,
        "previous_avg": 80.0, "current_avg": 100.0, "change_pct": 25.0, "reasoning": "r",
    }])


async def test_a_p99_shift_doesnt_warn_while_the_budget_is_fine(heuristic_slo_agent, memory_telemetry_store):
    assert await _shift(heuristic_slo_agent, memory_telemetry_store, "loosen", 110.0) == []


async def test_a_warning_says_it_in_statements_when_the_budget_is_short(heuristic_slo_agent, memory_telemetry_store):
    [warning] = await _shift(heuristic_slo_agent, memory_telemetry_store, "loosen", 110.0, slow=0.009)
    assert warning.description.startswith("Suggested 99% under ")
    assert warning.description.endswith(f" in place of 99% under 110 ms for {OPERATION} latency.")
    assert warning.params["suggested_target"] > 790  # at or above the floor, not p99 x 1.35


async def test_a_tightening_never_goes_under_the_floor(heuristic_slo_agent, memory_telemetry_store):
    [advice] = await _shift(heuristic_slo_agent, memory_telemetry_store, "tighten", 2000.0, slow=0.008)
    assert advice.params["new_target"] > 790  # 135 ms would leave 20% on this traffic
    assert advice.description.endswith(f" in place of 99% under 2000 ms for {OPERATION} latency.")


async def test_a_warning_past_the_cap_has_no_number(heuristic_slo_agent, memory_telemetry_store):
    await _operation()
    await _heavy_tail(memory_telemetry_store, slow=0.009)
    await save_slo(SloType.LATENCY, 150.0)
    histories = await baseline_histories(get_tenant_id(), [OperationKey(SERVICE, OPERATION)], _ago())
    heuristic_slo_agent._histories_by_tenant[get_tenant_id()] = histories

    [warning] = await heuristic_slo_agent._decide_target_adjustments([{
        "service": SERVICE, "operation": OPERATION, "metric": "latency_p99_ms", "direction": "loosen",
        "previous_avg": 80.0, "current_avg": 100.0, "change_pct": 25.0, "reasoning": "r",
    }])

    assert warning.description == f"No new target suggested for {OPERATION} latency."
    assert warning.params["past_cap"] == (
        "0.9% of requests over the last 2 days take about 800 ms, so 99% under 150 ms leaves 10% of the budget. "
        "Raising it far enough to leave half would mean the SLO no longer sees those requests."
    )
    assert warning.params["suggested_target"] is None and warning.params["suggested_target_statement"] is None


@pytest.mark.parametrize(("target", "error_rate", "left", "risk"), [
    (0.9999, 0.00005, 0.50, ProposalRisk.ROOMY),
    (0.9998, 0.00015, 0.25, ProposalRisk.TIGHT),
    (0.9996, 0.00035, 0.12, ProposalRisk.TIGHT),  # 12.5%, rounded down
    (0.999, 0.00095, 0.05, ProposalRisk.RISKY),
])
def test_availabilitys_budget_left_isnt_read_off_a_rounded_baseline(target, error_rate, left, risk):
    _, normal = heuristic_availability_target(error_rate, error_rate, 0.0, "critical")
    assert normal == 1.0 - error_rate

    proposal = SloProposal(
        id="p", agent_id="slo-agent", service_name=SERVICE, operation_name=OPERATION, slo_type=SloType.AVAILABILITY,
        proposed_target=target, reasoning="r", observed_baseline=normal, headroom_pct=0.0,
    )

    assert proposal.observed_budget_left == left
    assert risk_of(SloType.AVAILABILITY, target, normal, None, 100.0, 100.0) == risk


def test_a_share_of_exactly_0_serves_0_not_null():
    proposal = SloProposal(
        id="p", agent_id="slo-agent", service_name=SERVICE, operation_name=OPERATION, slo_type=SloType.LATENCY,
        proposed_target=1.0, reasoning="r", observed_baseline=100.0, headroom_pct=0.0, observed_share=0.0,
    )
    assert proposal.observed_budget_left == 0.0
    assert budget_left_rounded_down(None, 0.99) is None


async def test_the_cap_doesnt_read_a_last_reading_as_a_known_baseline():
    """Reading 60 on a steady hourly p99 of 127: raised as usual, not stopped at a cap of 120."""
    key = OperationKey(SERVICE, OPERATION)
    window = _bimodal(0.008, 180.0)
    proposal = {"service": SERVICE, "operation": OPERATION, "type": "latency", "target": 66.0, "baseline": 60.0, "reasoning": "r"}
    agent = SloAgent()

    fresh = agent._with_evidence(proposal, {"latency_p99_ms": 60.0}, {key: _hours(127.0)}, {key: window}, NOW)

    assert 170.0 < fresh["target"] <= 254.0
    assert "at_cap" not in fresh
    assert fresh["reasoning"].startswith("Latency SLO based on normal p99 of 127 ms. Raised from 66 ms to ")

    # A real baseline does hold it down, through the same path.
    known = agent._with_evidence(proposal, {"baseline_latency_p99_ms": 60.0}, {key: _hours(127.0)}, {key: window}, NOW)
    assert known["target"] == 120.0 and known["at_cap"]


def test_a_real_baseline_still_holds_the_cap_down():
    """A slowdown lasting most of the history doesn't become normal, if the baseline says otherwise."""
    kept = with_threshold_floor(
        {"type": "latency", "target": 110.0, "baseline": 100.0, "reasoning": "r"}, _bimodal(0.008, 800.0), _hours(400.0), NOW, known_baseline=100.0,
    )
    assert kept["target"] == 200.0
    assert kept["reasoning"].startswith("Latency SLO based on normal p99 of 100 ms.")


TIGHT_VERDICT = "This is tight but achievable if current baselines support it."
CALIBRATED = "This is a well-calibrated target."


@pytest.mark.parametrize(("verdict", "risk", "stays"), [
    (TIGHT_VERDICT, ProposalRisk.TIGHT, True),
    (TIGHT_VERDICT, ProposalRisk.ROOMY, False),
    (TIGHT_VERDICT, ProposalRisk.RISKY, False),
    (CALIBRATED, ProposalRisk.ROOMY, True),
    (CALIBRATED, ProposalRisk.TIGHT, False),
    (CALIBRATED, ProposalRisk.RISKY, False),
])
def test_a_verdict_stays_only_beside_a_chip_it_fits(verdict, risk, stays):
    text = f"Target 99.9% is in line. {verdict}"
    assert without_verdict(text, risk) == (text if stays else "Target 99.9% is in line.")


def test_no_risk_takes_every_verdict():
    assert without_verdict(f"Fine. {TIGHT_VERDICT} {CALIBRATED}") == "Fine."


def test_a_note_replaces_the_verdict():
    noted = _with_availability_note({"type": "availability", "target": 0.9945, "reasoning": f"In line. {CALIBRATED}"}, 0.995)
    assert CALIBRATED not in noted["reasoning"]
    assert noted["reasoning"].startswith("In line. 99.45% leaves 9% of the budget")

    few = with_threshold_floor(
        {"type": "latency", "target": 110.0, "baseline": 100.0, "reasoning": f"In line. {TIGHT_VERDICT}"}, _window([100.0] * 150 + [500.0] * 2), _hours(100.0), NOW,
    )
    assert TIGHT_VERDICT not in few["reasoning"] and few["reasoning"].startswith("In line. Only 152 requests")


async def test_a_persons_edit_takes_the_verdict_too(client, memory_telemetry_store):
    proposal = SloProposal(
        id=str(ULID()), agent_id="slo-agent", service_name=SERVICE, operation_name=OPERATION, slo_type=SloType.LATENCY,
        proposed_target=110.0, reasoning=f"Latency SLO based on normal p99 of 100 ms. {TIGHT_VERDICT}", observed_baseline=100.0, headroom_pct=10.0,
    )
    await storage.save_slo_proposal(proposal)

    resp = await client.patch(f"/api/slos/proposals/{proposal.id}", json={"proposed_target": 150.0})

    assert resp.status_code == 200, resp.text
    assert TIGHT_VERDICT not in (await storage.get_slo_proposal(proposal.id)).reasoning
