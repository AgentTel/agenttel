"""What the SLO and Error Budget agents read beside an SLI counts what the SLI counts (#353).

    a proposal's normals ──▶ the operation's hourly SLI over the server's baseline week, where its
        backtest, share and budget are (the all-spans baselines stay only beside the all-spans current
        values they're compared with); a latency one's is also what its cap is checked against
    burn attribution ──▶ each operation's bad requests by the rule, over the hour the burn rate is of

Both used to read every span under an operation's name while the budget read only what it served.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents.error_budget import ErrorBudgetAgent
from agenttel_server.agents.error_budget.attribution import attribute_burn_to_operations
from agenttel_server.data.storage import storage
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import SloBudget, SloType
from agenttel_server.models.telemetry_store import SpanRecord
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.slo.measure import measure_slos
from agenttel_server.platform.slo.proposals import sli_normal_p99
from agenttel_server.platform.telemetry.sketch_aggregator import SketchAggregator
from tests.sli_traffic import OPERATION, SERVICE, save_slo, seed_operation


def _span(operation: str, end: datetime, weight: float, *, kind: str, error: bool = False, ms: float = 50.0) -> SpanRecord:
    """A span with a parent, so its kind alone says whether it's an entry span."""
    return SpanRecord(
        trace_id=uuid.uuid4().hex, span_id=uuid.uuid4().hex[:16], parent_span_id="a-parent",
        service_name=SERVICE, operation_name=operation, span_kind=kind,
        start_time=end - timedelta(milliseconds=ms), end_time=end, duration_ms=ms,
        status_code=2 if error else 1, is_error=error, sample_weight=weight,
    )


async def _hourly(store, spans_an_hour: list[tuple], hours: int = 30, *, first: int = 1) -> None:
    """The same (kind, weight, failed[, ms]) spans in each of ``hours`` hours, the latest ``first`` hours ago."""
    now = datetime.now(timezone.utc)
    await store.write_spans(get_tenant_id(), [
        _span(OPERATION, now - timedelta(hours=h, minutes=30), weight, kind=kind, error=failed, ms=rest[0] if rest else 50.0)
        for h in range(first, first + hours)
        for kind, weight, failed, *rest in spans_an_hour
    ])


async def _analysis(agent, current: dict[str, float], *, server_baselines: bool = True) -> dict:
    """What the SLO agent makes of the traffic written, with these current values, and the server's
    baselines as the sketch pipeline writes them, over every span (or none, as with only an SDK's)."""
    await storage.record_metrics(SERVICE, OPERATION, current)
    if server_baselines:
        await SketchAggregator()._write_all_baselines({(get_tenant_id(), SERVICE, OPERATION)})
    return await agent.reason(await agent.observe())


async def _proposal(agent, store, spans_an_hour, current: dict[str, float], slo_type: str = "availability") -> dict:
    """The heuristic proposal of a type for an operation with this traffic over 30 hours."""
    await seed_operation(history=False)
    await _hourly(store, spans_an_hour)
    analysis = await _analysis(agent, current)
    [proposal] = [p for p in analysis["proposals"] if p["type"] == slo_type]
    return proposal


async def _availability_proposal(agent, store, spans_an_hour, current_error_rate: float) -> dict:
    return await _proposal(agent, store, spans_an_hour, {"computed_error_rate": current_error_rate})


async def test_a_proposal_on_an_operation_whose_inner_spans_diluted_its_failures(heuristic_slo_agent, memory_telemetry_store):
    """95 served and 5 failed an hour, beside 100 INTERNAL spans of its name: 5% of what it serves
    fails. Every span read 2.5%, and proposed 97%: accepted, it read 0% left from its first read."""
    proposal = await _availability_proposal(
        heuristic_slo_agent, memory_telemetry_store,
        [("SERVER", 95.0, False), ("SERVER", 5.0, True), ("INTERNAL", 100.0, False)], current_error_rate=0.025,
    )

    assert proposal["baseline"] == pytest.approx(0.95)
    assert "normal error rate 5.00%" in proposal["reasoning"]
    assert "above normal" not in proposal["reasoning"]  # the current 2.5% is of every span, as its baseline is
    assert proposal["target"] < 0.95
    slo = await save_slo(SloType.AVAILABILITY, proposal["target"])
    budget = (await measure_slos(get_tenant_id(), [slo]))[slo.id].budget
    assert (budget.total, budget.bad) == (3000.0, 150.0)
    assert budget.budget_remaining > 0


async def test_a_proposal_on_an_operation_whose_calls_out_fail(heuristic_slo_agent, memory_telemetry_store):
    """It serves 100 an hour and none fail; 5 of its calls out fail. Every span read 95.2% normal and
    proposed 94.5%, which nothing short of 5.5% failures would spend."""
    proposal = await _availability_proposal(
        heuristic_slo_agent, memory_telemetry_store,
        [("SERVER", 100.0, False), ("CLIENT", 5.0, True)], current_error_rate=5 / 105,
    )

    assert proposal["baseline"] == 1.0
    assert proposal["target"] >= 0.999
    assert "above normal" not in proposal["reasoning"]


async def test_an_operation_serving_everything_gets_a_proposal_whatever_its_calls_out_do(heuristic_slo_agent, memory_telemetry_store):
    """20 of its calls out fail an hour against 100 served: every span read 16.7%, past the 10% at
    which nothing is proposed, so it never got an availability SLO."""
    proposal = await _availability_proposal(
        heuristic_slo_agent, memory_telemetry_store,
        [("SERVER", 100.0, False), ("CLIENT", 20.0, True)], current_error_rate=20 / 120,
    )

    assert proposal["baseline"] == 1.0
    assert "above normal" not in proposal["reasoning"]


async def test_a_latency_proposal_rests_on_what_the_slo_would_count(heuristic_slo_agent, memory_telemetry_store):
    """It serves 100 an hour at 50 ms; 20 of its calls out an hour take 900 ms. Every span's p99 is
    about 909 ms, and the proposal rested on that, on an operation that answers in 50 ms."""
    proposal = await _proposal(
        heuristic_slo_agent, memory_telemetry_store,
        [("SERVER", 100.0, False, 50.0), ("CLIENT", 20.0, False, 900.0)],
        {"computed_latency_p99_ms": 900.0}, slo_type="latency",
    )

    assert proposal["baseline"] == pytest.approx(50.0, rel=0.03)
    assert proposal["target"] < 100.0
    assert "normal p99 of 50 ms" in proposal["reasoning"]


async def test_fast_inner_spans_dont_hold_a_latency_proposal_down(heuristic_slo_agent, memory_telemetry_store):
    """It serves 1,000 an hour, 8 of them at 150 ms and the rest at 100 ms, beside inner spans of its
    name weighing 100,000 at 5 ms. Every span's p99 is 5 ms: the proposal started there, and its cap,
    twice that, was 11 ms, which leaves nothing, so none was made. It's raised to 151 ms to leave half
    the budget, within twice the 100 ms it serves at."""
    proposal = await _proposal(
        heuristic_slo_agent, memory_telemetry_store,
        [("SERVER", 992.0, False, 100.0), ("SERVER", 8.0, False, 150.0), ("INTERNAL", 100_000.0, False, 5.0)],
        {"computed_latency_p99_ms": 5.0}, slo_type="latency",
    )

    assert proposal["baseline"] == pytest.approx(100.0, rel=0.01)
    assert proposal["target"] == 151.0
    assert proposal["reasoning"].startswith("Latency SLO based on normal p99 of 100 ms. Raised from ")
    assert "at_cap" not in proposal


async def test_slow_calls_out_dont_stand_in_for_the_week_the_cap_is_checked_against(heuristic_slo_agent, memory_telemetry_store):
    """A slowdown that lasted most of 14 days, 2% of requests at 800 ms for the first 8, doesn't become
    normal: the 6 days since, at 100 ms, are most of the server's baseline week, so the cap is 200 ms.
    That leaves nothing of the budget, so nothing is proposed. Its calls out those 6 days take 900 ms:
    the week over every span read 909 ms, and the proposal rested on that, at about 1,000 ms."""
    await seed_operation(history=False)
    await _hourly(memory_telemetry_store, [("SERVER", 980.0, False, 100.0), ("SERVER", 20.0, False, 800.0)], hours=190, first=145)
    await _hourly(
        memory_telemetry_store,
        [("SERVER", 992.0, False, 100.0), ("SERVER", 8.0, False, 800.0), ("CLIENT", 200.0, False, 900.0)], hours=144,
    )

    analysis = await _analysis(heuristic_slo_agent, {"computed_latency_p99_ms": 900.0})

    assert [p for p in analysis["proposals"] if p["type"] == "latency"] == []
    [skipped] = analysis["skipped_proposals"]
    assert (skipped["target"], skipped["operation"]) == (200.0, OPERATION)
    assert "so 200 ms leaves 0% of the budget" in skipped["reason"]


async def test_a_baseline_the_sdk_states_gives_way_to_a_lower_one_the_sli_reads(heuristic_slo_agent, memory_telemetry_store):
    """The SDK says 300 ms, and what the operation serves has taken 100 ms for 30 hours: it starts from
    100, as availability starts from the SLI's normal. One the SDK states lower than the SLI still
    holds it down: a slowdown lasting the whole history isn't normal (test_slo_proposal_floor)."""
    await seed_operation(history=False)
    await _hourly(memory_telemetry_store, [("SERVER", 1000.0, False, 100.0)])

    analysis = await _analysis(
        heuristic_slo_agent, {"latency_p99_ms": 300.0, "baseline_latency_p99_ms": 300.0}, server_baselines=False,
    )

    [proposal] = [p for p in analysis["proposals"] if p["type"] == "latency"]
    assert proposal["baseline"] == pytest.approx(100.0, rel=0.01)
    assert proposal["target"] < 150.0


async def test_a_day_over_every_span_isnt_a_day_of_what_it_serves(heuristic_slo_agent, memory_telemetry_store):
    """Its calls out under its name go back 30 hours, what it serves 10: the server's baselines, over
    every span, have their day, and the SLI hasn't. That's an operation with no baseline: proposed once
    it has 50 spans in 5 minutes, and provisional. The server's baselines made it ready, and not
    provisional, with a latency proposal resting on 909 ms."""
    await seed_operation(history=False)
    await _hourly(memory_telemetry_store, [("CLIENT", 20.0, False, 900.0)], hours=30)
    await _hourly(memory_telemetry_store, [("SERVER", 100.0, False, 50.0)], hours=10)

    few = await _analysis(heuristic_slo_agent, {"computed_latency_p99_ms": 900.0, "computed_span_count": 10.0})
    enough = await _analysis(heuristic_slo_agent, {"computed_span_count": 60.0})

    assert few["proposals"] == []
    assert {p["type"] for p in enough["proposals"]} == {"availability", "latency"}
    assert all(p["provisional"] for p in enough["proposals"])


def test_a_latency_normal_is_the_median_hourly_p99_over_the_servers_baseline_week():
    """As the server takes its own: the last 7 days, 24 hours with a p99 at least."""
    now = datetime(2026, 11, 1, 12, tzinfo=timezone.utc)

    def hours(p99: float, count: int, days_ago: float) -> list[dict]:
        return [{"timestamp": (now - timedelta(days=days_ago, hours=h)).isoformat(), "latency_p99_ms": p99} for h in range(count)]

    older = hours(900.0, 100, days_ago=8)
    assert sli_normal_p99(older + hours(100.0, 23, days_ago=1), now, days=7, min_hours=24) is None
    assert sli_normal_p99(older + hours(100.0, 24, days_ago=1), now, days=7, min_hours=24) == 100.0
    assert sli_normal_p99(hours(0.0, 50, days_ago=1) + hours(100.0, 24, days_ago=1), now, days=7, min_hours=24) == 100.0
    assert sli_normal_p99(hours(100.0, 13, days_ago=1) + hours(300.0, 12, days_ago=1), now, days=7, min_hours=24) == 100.0


async def test_attribution_names_the_operation_whose_served_requests_failed(memory_telemetry_store):
    """X served 100, none failed, and 20 of its calls out failed; Y served 100 and 10 failed. Y's budget
    burns. Error rate times throughput over every span named X, whose own budget spends nothing."""
    now = datetime.now(timezone.utc)
    when = now - timedelta(minutes=20)
    await storage.save_service(Service(name=SERVICE, first_seen=now - timedelta(days=30), last_seen=now))
    for operation in ("X", "Y"):
        await storage.save_operation(Operation(name=operation, service_name=SERVICE, last_seen=now))
    # As the streaming pipeline has them, over every span.
    await storage.record_metrics(SERVICE, "X", {"computed_error_rate": 20 / 120, "throughput_rpm": 120.0})
    await storage.record_metrics(SERVICE, "Y", {"computed_error_rate": 0.1, "throughput_rpm": 100.0})
    await memory_telemetry_store.write_spans(get_tenant_id(), [
        _span("X", when, 100.0, kind="SERVER"),
        _span("X", when, 20.0, kind="CLIENT", error=True),
        _span("Y", when, 90.0, kind="SERVER"),
        _span("Y", when, 10.0, kind="SERVER", error=True),
    ])
    x = await save_slo(SloType.AVAILABILITY, 0.95, operation="X")
    y = await save_slo(SloType.AVAILABILITY, 0.95, operation="Y")
    await storage.save_slo_budget(SloBudget(slo_id=x.id, budget_remaining=1.0, burn_rate=0.0))
    await storage.save_slo_budget(SloBudget(slo_id=y.id, budget_remaining=0.5, burn_rate=2.0))

    observed = await ErrorBudgetAgent().observe()

    [of_y] = [a for a in attribute_burn_to_operations(observed["budgets"], observed["operation_metrics"]) if a["slo_id"] == y.id]
    assert (of_y["top_burner"], of_y["burn_contribution_pct"]) == ("Y", 100.0)
    assert {op["operation"]: op["error_rate"] for op in of_y["operations"]} == {"Y": 0.1, "X": 0.0}
