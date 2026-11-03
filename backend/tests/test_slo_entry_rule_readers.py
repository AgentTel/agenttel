"""What the SLO and Error Budget agents read beside an SLI counts what the SLI counts (#353).

    an availability proposal's normal ──▶ the operation's hourly SLI, where its backtest and budget are
        (the all-spans baseline stays only beside the all-spans current error rate it's compared with)
    a latency proposal's ──▶ still the all-spans p99 baseline (a strict xfail below says so)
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


async def _hourly(store, spans_an_hour: list[tuple], hours: int = 30) -> None:
    """The same (kind, weight, failed[, ms]) spans in each of the last ``hours`` hours."""
    now = datetime.now(timezone.utc)
    await store.write_spans(get_tenant_id(), [
        _span(OPERATION, now - timedelta(hours=h, minutes=30), weight, kind=kind, error=failed, ms=rest[0] if rest else 50.0)
        for h in range(1, hours + 1)
        for kind, weight, failed, *rest in spans_an_hour
    ])


async def _proposal(agent, store, spans_an_hour, current: dict[str, float], slo_type: str = "availability") -> dict:
    """The heuristic proposal of a type for an operation with this traffic, its current values and
    server baselines as the sketch pipeline writes them, over every span."""
    await seed_operation(history=False)
    await storage.record_metrics(SERVICE, OPERATION, current)
    await _hourly(store, spans_an_hour)
    await SketchAggregator()._write_all_baselines({(get_tenant_id(), SERVICE, OPERATION)})
    analysis = await agent.reason(await agent.observe())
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


@pytest.mark.xfail(strict=True, reason=(
    "A latency proposal still starts from the all-spans p99 baseline: it's also the known baseline "
    "normal_p99 checks the hourly readings against, so it can't simply come from them. An owner's call."
))
async def test_a_latency_proposal_rests_on_what_the_slo_would_count(heuristic_slo_agent, memory_telemetry_store):
    """It serves 100 an hour at 50 ms; 20 of its calls out an hour take 900 ms. Every span's p99 is
    about 900 ms, and the proposal rests on that, on an operation that answers in 50 ms."""
    proposal = await _proposal(
        heuristic_slo_agent, memory_telemetry_store,
        [("SERVER", 100.0, False, 50.0), ("CLIENT", 20.0, False, 900.0)],
        {"computed_latency_p99_ms": 900.0}, slo_type="latency",
    )

    assert proposal["baseline"] == pytest.approx(50.0, rel=0.03)
    assert proposal["target"] < 100.0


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
