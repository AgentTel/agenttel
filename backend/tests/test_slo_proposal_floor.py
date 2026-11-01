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

from agenttel_server.agents.slo.agent import with_threshold_floor
from agenttel_server.agents.slo.benchmarks import latency_target_ms
from agenttel_server.agents.slo.recheck import recheck_update
from agenttel_server.data.storage import storage
from agenttel_server.models.slo import ProposalRisk, SloProposal, SloType
from agenttel_server.models.telemetry_store import OperationKey, SliBucket
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.slo.proposals import (
    budget_left_at,
    hour_met,
    observed_share,
    ratio_met,
    threshold_floor,
)
from agenttel_server.platform.slo.reads import baseline_windows
from agenttel_server.platform.telemetry_store import TelemetryStoreUnavailableError
from agenttel_server.platform.telemetry_store import histogram as hist
from tests.sli_traffic import OPERATION, SERVICE, seed_operation, write_traffic

NOW = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)


def _window(samples: list[float]) -> SliBucket:
    buckets: dict[int, float] = {}
    for sample in samples:
        hist.add(buckets, sample)
    return SliBucket(start=NOW - timedelta(days=14), total=float(len(samples)), errors=0.0, latency_p99_ms=None, latency=buckets)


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
    proposal = {"type": "latency", "target": target, "baseline": p99, "headroom_pct": 10.0, "reasoning": "Based on P99."}

    floored = with_threshold_floor(proposal, window)

    assert (floored["target"] > target) is raised
    assert floored["target"] >= latency_target_ms(hist.quantile(window.latency, 0.995)) or not raised
    if raised:
        assert "Raised to" in floored["reasoning"] and "half the budget" in floored["reasoning"]
        assert floored["headroom_pct"] == pytest.approx((floored["target"] / p99 - 1) * 100, abs=0.1)
    else:
        assert floored == proposal


@pytest.mark.parametrize("proposal", [
    {"type": "availability", "target": 0.999, "baseline": 0.9995, "reasoning": "r"},
])
def test_availability_has_no_floor(proposal):
    assert with_threshold_floor(proposal, _window([100.0] * 10)) == proposal


def test_no_histogram_no_floor_and_no_share():
    proposal = {"type": "latency", "target": 100.0, "baseline": 80.0, "reasoning": "r"}
    assert with_threshold_floor(proposal, None) == proposal
    empty = SliBucket(start=NOW, total=0.0, errors=0.0, latency_p99_ms=None, latency={})
    assert with_threshold_floor(proposal, empty) == proposal
    assert observed_share(SloType.LATENCY, 100.0, None) is None
    assert observed_share(SloType.LATENCY, 100.0, empty) is None
    assert observed_share(SloType.AVAILABILITY, 0.999, _window([100.0])) is None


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


async def _heavy_tail(store, slow: float = 0.008) -> None:
    """Hours of traffic where 0.8% of requests are slow: p99 is the fast bucket's, near the threshold
    a p99 rule would give, and that threshold would leave little of a 1% budget."""
    for h in range(1, 72):
        at = _ago(hours=h, minutes=1)
        await write_traffic(store, SERVICE, OPERATION, requests=1000 * (1 - slow), latency_ms=100.0, at=at)
        await write_traffic(store, SERVICE, OPERATION, requests=1000 * slow, latency_ms=800.0, at=at)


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


async def test_a_new_proposal_gets_the_floor_and_serves_its_share(heuristic_slo_agent, memory_telemetry_store, client):
    await _operation()
    await _heavy_tail(memory_telemetry_store)

    await heuristic_slo_agent.run_cycle()

    proposal = await _latency_proposal()
    # The metrics say a p99 of 100 ms, but 0.8% of requests take 800 ms: a threshold near 100 spends
    # 80% of a 1% budget. The floor is the 99.5th percentile, in the slow bucket.
    assert proposal.proposed_target > 790.0  # the slow bucket's middle, rounded up
    assert proposal.observed_share == 1.0
    assert proposal.observed_share_days == 14
    assert proposal.observed_share_from is not None
    assert "Raised to" in proposal.reasoning

    served = (await client.get("/api/slos/proposals", params={"status": "pending"})).json()["data"]
    [row] = [p for p in served if p["id"] == proposal.id]
    assert row["observed_share"] == 1.0 and row["observed_share_days"] == 14 and row["observed_share_from"]
    assert row["objective"] == 0.99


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
    await _heavy_tail(memory_telemetry_store)
    proposal = await _pending(110.0)

    await heuristic_slo_agent.run_cycle()

    stored = await storage.get_slo_proposal(proposal.id)
    assert stored.proposed_target > 790.0
    assert stored.previous_target == 110.0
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


async def test_a_store_that_cant_answer_leaves_a_proposal_without_a_share(heuristic_slo_agent, memory_telemetry_store, monkeypatch):
    from agenttel_server.agents.slo import agent as agent_module

    async def down(*args: object, **kwargs: object) -> dict:
        raise TelemetryStoreUnavailableError("down")

    await _operation()
    await _heavy_tail(memory_telemetry_store)
    monkeypatch.setattr(agent_module, "baseline_windows", down)

    await heuristic_slo_agent.run_cycle()

    proposal = await _latency_proposal()
    assert proposal.observed_share is None and proposal.observed_share_days is None
    assert proposal.risk != ProposalRisk.ROOMY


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
