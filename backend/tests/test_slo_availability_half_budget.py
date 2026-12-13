"""The agent's own availability target leaves at least half its error budget at the rate it rests on.

A latency threshold already did: it's raised until the requests it reads leave half the budget
(``with_threshold_floor``). An availability target was the normal availability less 5% to 50% of the
error rate (``compute_dynamic_headroom``), so it left a third of its budget at that rate or less: a
steady standard-tier operation at 0.3% errors got 99.67%, which leaves 9%, so its card read Risky and,
once accepted, its SLO read at risk, though nothing about the operation had changed.

    the error rate the target rests on: the baseline's (the SDK's, or the SLI's after a day), or with
    none the sample's 95% upper bound (sample.error_rate_upper_bound)
        └─▶ 1 − 2 × that rate, rounded down onto the agent's steps (0.01 points over 99%, 0.5 points
            at or under it), at most the tier's ceiling, never under the 90% an SLO accepts
            (benchmarks.half_budget_target): the highest step that leaves at least half the budget
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.agents.slo.benchmarks import (
    AVAILABILITY_STEP,
    LOW_AVAILABILITY,
    get_benchmark_for_tier,
    heuristic_availability_target,
    heuristic_latency_target,
    on_the_steps,
)
from agenttel_server.agents.slo.sample import error_rate_upper_bound
from agenttel_server.data.storage import storage
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import ProposalRisk, SloDefinition, SloType
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.slo.measure import measure_slos
from agenttel_server.platform.slo.proposals import budget_left_as_read
from tests.sli_traffic import OPERATION, SERVICE, write_traffic

TIERS = ("critical", "standard", "background")
RATES = (0.001, 0.003, 0.005, 0.008)


def _ceiling(tier: str) -> float:
    return float(get_benchmark_for_tier(tier)["availability_target"])


def _next_step(target: float) -> float:
    """The step above ``target``: 0.01 points from 99%, 0.5 points under it."""
    return round(target + (0.0001 if target >= LOW_AVAILABILITY else AVAILABILITY_STEP), 4)


def _left(target: float, error_rate: float) -> float:
    """The share of ``target``'s budget left at ``error_rate``, as a card and its chip read it."""
    left = budget_left_as_read(target, 1.0 - error_rate)
    assert left is not None
    return left


# --- on a baseline error rate ---------------------------------------------------------------------------


@pytest.mark.parametrize("cv", [0.0, 0.2, 0.33])  # the spread that used to set the headroom
@pytest.mark.parametrize("tier", TIERS)
@pytest.mark.parametrize("rate", RATES)
def test_a_steady_operations_target_leaves_at_least_half_its_budget(rate, tier, cv):
    target, normal = heuristic_availability_target(rate, rate, rate * cv, tier)

    assert normal == pytest.approx(1.0 - rate)
    assert _left(target, rate) >= 0.5
    assert on_the_steps(target) and target <= _ceiling(tier)
    if target < _ceiling(tier):
        assert _left(_next_step(target), rate) < 0.5  # the highest step that leaves half


@pytest.mark.parametrize(("rate", "targets"), [
    (0.001, (0.998, 0.998, 0.99)),  # background: its 99% ceiling, 90% left
    (0.003, (0.994, 0.994, 0.99)),  # was 99.67% standard, 9% left
    (0.005, (0.99, 0.99, 0.99)),
    (0.008, (0.98, 0.98, 0.98)),  # 98.4%, rounded down to a 0.5-point step: 60% left
])
def test_the_targets_by_tier(rate, targets):
    assert tuple(heuristic_availability_target(rate, rate, 0.0, tier)[0] for tier in TIERS) == targets


@pytest.mark.parametrize(("tier", "rate", "target"), [
    ("critical", 0.0, 0.9999),  # no errors: the ceiling, never 100%
    ("standard", 0.0, 0.999),
    ("background", 0.0, 0.99),
    ("critical", 0.00001, 0.9999),  # 99.998% would leave half: the ceiling holds it
    ("standard", 0.0002, 0.999),
    ("background", 0.003, 0.99),
])
def test_the_tiers_ceiling_still_caps_it(tier, rate, target):
    assert heuristic_availability_target(rate, rate, 0.0, tier)[0] == target


@pytest.mark.parametrize("rate", [0.05, 0.06, 0.09])
def test_never_under_the_90_percent_an_slo_accepts(rate):
    """Over 5% of requests failing, half the budget would take a target under 90%: 90% it is."""
    assert heuristic_availability_target(rate, rate, 0.0, "standard")[0] == 0.9


def test_a_degraded_reading_doesnt_set_it():
    """5% failing now, 0.5% as normal: the target leaves half the budget at the normal rate."""
    assert heuristic_availability_target(0.05, 0.005, 0.0, "critical") == (0.99, 0.995)


# --- on a sample, with no baseline ---------------------------------------------------------------------


@pytest.mark.parametrize("tier", TIERS)
@pytest.mark.parametrize(("failed", "requests"), [
    (0, 1_000), (0, 4_512), (1, 2_000), (20, 10_000), (30, 10_000), (96, 10_000), (16, 1_000),
])
def test_on_a_sample_it_leaves_half_the_budget_at_the_bound(failed, requests, tier):
    """The bound is the most the sample says the error rate is, at 95%: half the budget left there is at
    least half at the measured rate, which is under it."""
    bound = error_rate_upper_bound(failed, requests)
    target, supported = heuristic_availability_target(bound, None, 0.0, tier)

    assert supported == pytest.approx(1.0 - bound)
    assert _left(target, bound) >= 0.5
    assert _left(target, failed / requests) >= 0.5
    assert on_the_steps(target) and target <= _ceiling(tier)
    if target < _ceiling(tier):
        assert _left(_next_step(target), bound) < 0.5


@pytest.mark.parametrize(("failed", "requests", "target"), [
    (0, 1_000, 0.9909),  # at most 0.4502% failing: 99.0996%, rounded down
    (16, 1_000, 0.935),  # at most 3.01%: 93.97%, rounded down to a 0.5-point step
    (96, 10_000, 0.97),  # at most 1.29%: 97.42%
])
def test_the_agents_card_on_a_sample(failed, requests, target):
    entry = {
        "service": SERVICE, "operation": OPERATION, "tier": "standard", "error_rate": failed / requests,
        "sli_requests": requests, "sli_errors": failed, "sli_error_rate": failed / requests, "latency_p99_ms": 0,
    }
    [card] = SloAgent()._heuristic_proposals([entry])

    assert card["type"] == "availability" and card["target"] == target
    assert card["reasoning"].startswith(f"Availability SLO based on {failed:,} failed of {requests:,} requests")


# --- latency is as it was ------------------------------------------------------------------------------


def test_latency_is_unchanged():
    entry = {
        "service": SERVICE, "operation": OPERATION, "tier": "standard", "error_rate": 0.003,
        "baseline_error_rate": 0.003, "latency_p99_ms": 100.0, "baseline_latency_p99_ms": 100.0,
    }
    proposals = {p["type"]: p for p in SloAgent()._heuristic_proposals([entry])}

    assert heuristic_latency_target(100.0, 100.0, 0.0, "standard") == (110.0, 100.0)
    assert (proposals["latency"]["target"], proposals["latency"]["headroom_pct"]) == (110.0, 10.0)


# --- a steady operation, through the agent, accepted -----------------------------------------------------


async def test_a_steady_operations_card_reads_roomy_and_its_slo_starts_with_half_the_budget(
    heuristic_slo_agent, memory_telemetry_store,
):
    """72 hours of 10,000 requests with 30 failed in each, no SDK: the SLI's own normal of 0.3% after a
    day. The card proposes 99.4%, which those requests leave half of, and reads Roomy. Accepted, its SLO
    has half its budget left and is healthy. With 10% to 50% of the error rate as headroom it was 99.67%
    or under, with 9% to 33% left."""
    now = datetime.now(timezone.utc)
    await storage.save_service(Service(name=SERVICE, first_seen=now - timedelta(days=3), last_seen=now))
    await storage.save_operation(Operation(name=OPERATION, service_name=SERVICE, last_seen=now, span_kind="SERVER"))
    await storage.record_metrics(SERVICE, OPERATION, {
        "error_rate": 0.003, "latency_p99_ms": 120.0, "throughput_rpm": 10_000 / 60, "computed_span_count": 5_000.0,
    })
    for hours in range(72):
        await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=10_000, errors=30, at=now - timedelta(hours=hours, minutes=1))

    await heuristic_slo_agent.run_cycle()

    [card] = [p for p in await storage.list_slo_proposals("pending") if p.slo_type == SloType.AVAILABILITY]
    assert card.proposed_target == 0.994
    assert card.reasoning.startswith("Availability SLO based on normal error rate 0.30%")
    assert card.observed_share == pytest.approx(0.997)
    assert card.observed_budget_left == 0.5
    assert "99.4% leaves 50% of the budget over" in card.reasoning
    assert card.risk == ProposalRisk.ROOMY

    slo = SloDefinition(
        id=str(uuid.uuid4()), name="checkout-availability", service_name=SERVICE, operation_name=OPERATION,
        slo_type=SloType.AVAILABILITY, target=card.proposed_target,
    )
    await storage.save_slo(slo)
    budget = (await measure_slos(get_tenant_id(), [slo]))[slo.id].budget
    assert budget.budget_remaining == pytest.approx(0.5)
    assert budget.status == "healthy"
