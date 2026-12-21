"""A quiet operation's normal error rate, and the target it's offered.

    the median of the hourly error rates over the week (as the server takes its own)
        is 0, though under one failure is expected in a typical hour, and requests came on
        5 days or more ──▶ the median of the daily rates (baselines.sli_baselines)
    otherwise ──▶ the hourly median, as before

At 60 requests an hour failing 1%, most hours have no failure, so the hourly median was 0 and a
standard operation was offered 99.9%, which it burns at 10 times. A median of days still leaves out a
short outage, as the hourly one does: an outage of up to a day touches at most 2 of the days.

Counts are placed by hand, hours counted back from the hour going on, each day a block of 24 of them:
back 1 to 23 the first, 24 to 47 the second, and so on; the week's oldest hour, back 168, joins the
seventh. Failures are kept out of more than half the hours where the hourly median must be 0.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone

import pytest
from ulid import ULID

from agenttel_server.agents.slo import agent as slo_agent_module
from agenttel_server.agents.slo.benchmarks import half_budget_target
from agenttel_server.data.storage import storage
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import SloProposal, SloType
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.telemetry.sketch_aggregator import SketchAggregator
from tests.sli_traffic import OPERATION, SERVICE, write_traffic
from tests.test_slo_entry_rule_readers import _availability_proposal
from tests.test_slo_proposal_recheck import MODEL_SAID, _Model, _models_availability

HOUR = timedelta(hours=1)
WEEK = range(1, 169)  # every hour of the week but the one going on
FAILING = {2, 5, 8, 11, 14, 17, 20}  # 7 hours of each day's 24, by their place in the day


class _Frozen(datetime):
    """The SLO agent's clock, held still, so a test's hours are the agent's hours."""

    at = datetime(2026, 1, 1, tzinfo=timezone.utc)

    @classmethod
    def now(cls, tz=None):
        return cls.at


@pytest.fixture
def now(monkeypatch) -> datetime:
    _Frozen.at = datetime.now(timezone.utc)
    monkeypatch.setattr(slo_agent_module, "datetime", _Frozen)
    return _Frozen.at


def _seen_at(now: datetime, back: int) -> datetime:
    """Inside the hour ``back`` hours before the one going on, never after ``now``."""
    on_the_hour = now.replace(minute=0, second=0, microsecond=0)
    return on_the_hour - back * HOUR + (now - on_the_hour) / 2


async def _served(store, now: datetime, hours: range, counts: Callable[[int], tuple[float, float]]) -> None:
    """``counts(back)``: the (requests, failed) of the hour ``back`` hours ago, for each hour of ``hours``."""
    await storage.save_service(Service(name=SERVICE, tier="standard", first_seen=now - timedelta(days=30), last_seen=now))
    await storage.save_operation(Operation(name=OPERATION, service_name=SERVICE, last_seen=now))
    # The rate over the last few minutes: the agent proposes only at 1 a minute or more, which a quiet
    # operation reaches in the minutes its requests bunch up.
    await storage.record_metrics(SERVICE, OPERATION, {"computed_throughput_rpm": 1.0})
    for back in hours:
        requests, failed = counts(back)
        if requests:
            await write_traffic(store, SERVICE, OPERATION, requests=requests, errors=failed, at=_seen_at(now, back))


def _steady(requests: float, failed: float = 2.0) -> Callable[[int], tuple[float, float]]:
    """``requests`` an hour, ``failed`` of them in each of 7 hours a day."""
    return lambda back: (requests, failed if back % 24 in FAILING else 0.0)


def _down(counts: Callable[[int], tuple[float, float]], hours: range) -> Callable[[int], tuple[float, float]]:
    """``counts``, with every request failing in ``hours``."""
    def with_outage(back: int) -> tuple[float, float]:
        requests, failed = counts(back)
        return (requests, requests) if back in hours else (requests, failed)
    return with_outage


async def _analysis(agent, current_error_rate: float = 0.0) -> dict:
    """What the SLO agent makes of the operation, with the server's own baselines (over every span)
    written as the sketch pipeline writes them."""
    await storage.record_metrics(SERVICE, OPERATION, {
        "computed_error_rate": current_error_rate, "computed_latency_p99_ms": 100.0, "computed_span_count": 600.0,
    })
    await SketchAggregator()._write_all_baselines({(get_tenant_id(), SERVICE, OPERATION)})
    return await agent.reason(await agent.observe())


async def _targets(agent, current_error_rate: float = 0.0) -> dict[str, object]:
    """The SLO agent's availability proposal for the operation, or what it said instead."""
    analysis = await _analysis(agent, current_error_rate)
    proposals = [p for p in analysis["proposals"] if p["type"] == "availability"]
    return proposals[0] if proposals else {"skipped": analysis["skipped_proposals"]}


# --- the table: a standard operation, a week of data unless said ------------------------------------


async def test_60_an_hour_failing_1_percent_is_offered_98_not_99_9(heuristic_slo_agent, memory_telemetry_store, now):
    """2 failed in each of 7 hours a day: 14 of 1,440 a day, 0.97%. 17 hours of the day have no failure."""
    await _served(memory_telemetry_store, now, WEEK, _steady(60))

    proposal = await _targets(heuristic_slo_agent, current_error_rate=0.01)

    assert proposal["target"] == half_budget_target(14 / 1440, "standard") == 0.98
    assert proposal["baseline"] == pytest.approx(1 - 14 / 1440)
    assert proposal["reasoning"].startswith("Availability SLO based on normal error rate 0.97%")
    # The server's own hourly median stays 0: 1% now is the operation's normal, not above it.
    assert "above normal" not in proposal["reasoning"]


@pytest.mark.parametrize("outage", [range(50, 55), range(46, 51)], ids=["inside a day", "across a day's edge"])
async def test_one_five_hour_outage_doesnt_move_that_target(heuristic_slo_agent, memory_telemetry_store, now, outage):
    await _served(memory_telemetry_store, now, WEEK, _down(_steady(60), outage))

    assert (await _targets(heuristic_slo_agent))["target"] == 0.98


async def test_600_an_hour_failing_0_1_percent_is_offered_about_99_8(heuristic_slo_agent, memory_telemetry_store, now):
    """2 failed in each of 7 hours a day: 14 of 14,400, 0.097%, 0.58 failures expected in a typical hour."""
    await _served(memory_telemetry_store, now, WEEK, _steady(600))

    assert (await _targets(heuristic_slo_agent))["target"] == half_budget_target(14 / 14_400, "standard") == 0.998


async def test_5_an_hour_failing_12_percent_gets_no_availability_proposal(heuristic_slo_agent, memory_telemetry_store, now):
    """2 failed in each of 7 hours a day: 14 of 120, 11.7%. 10% or more as normal gets no target."""
    await _served(memory_telemetry_store, now, WEEK, _steady(5))

    analysis = await _analysis(heuristic_slo_agent)
    assert [p["type"] for p in analysis["proposals"]] == ["latency"]  # the operation is proposed for, but not availability


async def test_a_models_99_9_is_held_to_the_new_bound(heuristic_slo_agent, memory_telemetry_store, now, monkeypatch):
    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda *_a, **_k: _Model(_models_availability(0.999)))
    await _served(memory_telemetry_store, now, WEEK, _steady(60))
    await storage.record_metrics(SERVICE, OPERATION, {"computed_error_rate": 0.0, "computed_span_count": 600.0})

    await heuristic_slo_agent.run_cycle()

    [card] = [p for p in await storage.list_slo_proposals("pending") if p.slo_type == SloType.AVAILABILITY]
    assert card.proposed_target == 0.98
    assert card.reasoning.startswith(MODEL_SAID)


async def test_a_card_already_waiting_moves_at_its_next_daily_check(heuristic_slo_agent, memory_telemetry_store, now):
    await _served(memory_telemetry_store, now, WEEK, _steady(60))
    await storage.record_metrics(SERVICE, OPERATION, {"computed_error_rate": 0.0, "computed_span_count": 600.0})
    waiting = SloProposal(
        id=str(ULID()), agent_id="slo-agent", service_name=SERVICE, operation_name=OPERATION,
        slo_type=SloType.AVAILABILITY, proposed_target=0.999, reasoning="Availability SLO based on normal error rate 0.00%.",
        observed_baseline=1.0, headroom_pct=0.1, created_at=now - timedelta(days=2), data_hours=150.0,
        rechecked_at=now - timedelta(hours=25), observed_share=0.99, observed_share_days=14,
        observed_share_from=(now - timedelta(days=7)).isoformat(),
    )
    await storage.save_slo_proposal(waiting)

    await heuristic_slo_agent.run_cycle()

    card = await storage.get_slo_proposal(waiting.id)
    assert (card.proposed_target, card.previous_target) == (0.98, 0.999)
    assert card.rechecked_at == now


# --- what stays as it was (guards: each passes before the change too) ------------------------------


async def test_guard_5_an_hour_with_1_failure_in_the_week_keeps_99_9(heuristic_slo_agent, memory_telemetry_store, now):
    await _served(memory_telemetry_store, now, WEEK, lambda back: (5.0, 1.0 if back == 30 else 0.0))

    assert (await _targets(heuristic_slo_agent))["target"] == 0.999


@pytest.mark.parametrize("requests", [5.0, 60.0, 120.0, 600.0])
@pytest.mark.parametrize("outage", [
    range(30, 31), range(30, 32), range(30, 33), range(30, 42),  # 1, 2, 3 and 12 hours, inside a day
    range(47, 49), range(46, 49), range(42, 54),  # 2, 3 and 12 hours, across a day's edge
], ids=["1h", "2h", "3h", "12h", "2h across", "3h across", "12h across"])
async def test_guard_a_clean_operation_with_one_outage_keeps_99_9(
    heuristic_slo_agent, memory_telemetry_store, now, requests, outage,
):
    await _served(memory_telemetry_store, now, WEEK, _down(lambda back: (requests, 0.0), outage))

    assert (await _targets(heuristic_slo_agent))["target"] == 0.999


async def test_guard_25_hours_at_5_an_hour_with_one_dead_hour_keeps_99_9(heuristic_slo_agent, memory_telemetry_store, now):
    await _served(memory_telemetry_store, now, range(1, 26), _down(lambda back: (5.0, 0.0), range(10, 11)))

    assert (await _targets(heuristic_slo_agent))["target"] == 0.999


async def test_guard_under_5_days_nothing_changes(heuristic_slo_agent, memory_telemetry_store, now):
    """4 days: the hours back 0 to 95, the hour going on included, are 4 blocks of 24."""
    await _served(memory_telemetry_store, now, range(0, 96), _steady(60))

    assert (await _targets(heuristic_slo_agent))["target"] == 0.999


async def test_guard_60_an_hour_with_no_failures_keeps_99_9(heuristic_slo_agent, memory_telemetry_store, now):
    await _served(memory_telemetry_store, now, WEEK, lambda back: (60.0, 0.0))

    assert (await _targets(heuristic_slo_agent))["target"] == 0.999


async def test_guard_a_busy_operation_with_one_bad_afternoon_keeps_its_hourly_median(
    heuristic_slo_agent, memory_telemetry_store, now,
):
    """The docs' example: 1,000 an hour, 1 failing in each, and one afternoon at 10%."""
    afternoon = range(40, 44)
    await _served(memory_telemetry_store, now, WEEK, lambda back: (1000.0, 100.0 if back in afternoon else 1.0))

    proposal = await _targets(heuristic_slo_agent)
    assert proposal["target"] == 0.998
    assert proposal["baseline"] == pytest.approx(0.999)


async def test_guard_6000_an_hour_failing_0_1_percent_keeps_99_8(heuristic_slo_agent, memory_telemetry_store, now):
    await _served(memory_telemetry_store, now, WEEK, lambda back: (6000.0, 6.0))

    assert (await _targets(heuristic_slo_agent))["target"] == 0.998


async def test_guard_the_current_rate_is_still_compared_with_the_servers_median(heuristic_slo_agent, memory_telemetry_store, now):
    """A busy operation's normal is its hourly median, the server's too: 5% now is above it."""
    await _served(memory_telemetry_store, now, WEEK, lambda back: (1000.0, 1.0))

    proposal = await _targets(heuristic_slo_agent, current_error_rate=0.05)
    assert "Current error rate 5.00% is above normal" in proposal["reasoning"]


async def test_guard_where_the_servers_median_isnt_0_the_current_rate_is_compared_with_it(
    heuristic_slo_agent, memory_telemetry_store,
):
    """95 served and 5 failed an hour, beside 100 inner spans of its name: the server's median over every
    span is 2.5%, the SLI's normal 5%. 4% now is above the server's 2.5%, though under the SLI's 5%."""
    proposal = await _availability_proposal(
        heuristic_slo_agent, memory_telemetry_store,
        [("SERVER", 95.0, False), ("SERVER", 5.0, True), ("INTERNAL", 100.0, False)], current_error_rate=0.04,
    )

    assert "normal error rate 5.00%" in proposal["reasoning"]
    assert "Current error rate 4.00% is above normal" in proposal["reasoning"]
