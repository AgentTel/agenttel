"""What the SLO and Error Budget agents read beside an SLI counts what the SLI counts.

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
from ulid import ULID

from agenttel_server.agents.error_budget import ErrorBudgetAgent
from agenttel_server.agents.error_budget.attribution import attribute_burn_to_operations
from agenttel_server.agents.slo import agent as slo_agent_module
from agenttel_server.data.storage import storage
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import SloBudget, SloProposal, SloType
from agenttel_server.models.telemetry_store import SliBucket, SpanRecord
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.slo.measure import measure_slos
from agenttel_server.platform.telemetry.baselines import (
    baseline_window,
    hourly_baselines,
    in_baseline_week,
)
from agenttel_server.platform.telemetry.sketch_aggregator import SketchAggregator
from tests.sli_traffic import OPERATION, SERVICE, save_slo, seed_operation
from tests.test_slo_proposal_per_type import _says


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
    provisional, with a latency proposal resting on 909 ms. Its availability waits: 1,000 requests
    with none failed can't say whether this critical-tier operation is at 99.9%
    (test_slo_proposal_sample_bound.py)."""
    await seed_operation(history=False)
    await _hourly(memory_telemetry_store, [("CLIENT", 20.0, False, 900.0)], hours=30)
    await _hourly(memory_telemetry_store, [("SERVER", 100.0, False, 50.0)], hours=10)

    few = await _analysis(heuristic_slo_agent, {"computed_latency_p99_ms": 900.0, "computed_span_count": 10.0})
    enough = await _analysis(heuristic_slo_agent, {"computed_span_count": 60.0})

    assert few["proposals"] == []
    assert {p["type"] for p in enough["proposals"]} == {"latency"}
    assert all(p["provisional"] for p in enough["proposals"])
    [latency] = [p for p in enough["proposals"] if p["type"] == "latency"]
    assert latency["baseline"] == pytest.approx(50.0, rel=0.03)  # it started from 900 ms, and proposed 968
    assert latency["target"] < 100.0


async def test_a_first_day_latency_proposal_starts_from_what_the_slo_would_count(heuristic_slo_agent, memory_telemetry_store):
    """10 hours: it serves 100 an hour at 50 ms, and 20 of its calls out an hour take 900 ms. Under a
    day there's no normal, so a proposal starts from where its SLI is so far. It started from every
    span's current p99, 900 ms, and proposed 968 ms on an operation answering in 50 ms."""
    await seed_operation(history=False)
    await _hourly(memory_telemetry_store, [("SERVER", 100.0, False, 50.0), ("CLIENT", 20.0, False, 900.0)], hours=10)

    analysis = await _analysis(heuristic_slo_agent, {"computed_latency_p99_ms": 900.0, "computed_span_count": 60.0})

    [proposal] = [p for p in analysis["proposals"] if p["type"] == "latency"]
    assert proposal["provisional"] is True
    assert proposal["baseline"] == pytest.approx(50.0, rel=0.03)
    assert proposal["target"] < 100.0
    assert "normal p99 of 50 ms" in proposal["reasoning"]


async def test_a_first_hour_latency_proposal_waits_for_a_normal_p99(heuristic_slo_agent, memory_telemetry_store):
    """Its first minutes, where a new operation's first proposal is made: no whole hour of readings yet,
    only what it served since it started. With no baseline either there's no normal p99 to cap a latency
    target at, so that one waits for 5 hours with requests and says why (test_slo_latency_first_hours).
    Its availability waits too, and says for what: 100 requests can't say whether this critical-tier
    operation is at 99.9% (test_slo_proposal_sample_bound.py, test_slo_availability_wait.py)."""
    await seed_operation(history=False)
    now = datetime.now(timezone.utc)
    await memory_telemetry_store.write_spans(get_tenant_id(), [
        _span(OPERATION, now - timedelta(seconds=30), 100.0, kind="SERVER", ms=50.0),
        _span(OPERATION, now - timedelta(seconds=30), 20.0, kind="CLIENT", ms=900.0),
    ])

    analysis = await _analysis(
        heuristic_slo_agent, {"computed_latency_p99_ms": 900.0, "computed_span_count": 60.0}, server_baselines=False,
    )

    assert analysis["proposals"] == []
    waiting, availability = analysis["skipped_proposals"]
    assert (waiting["slo_type"], waiting["target"]) == ("latency", None)
    assert waiting["hourly_readings"] <= 1  # its 30 seconds, in this hour or across its top
    assert (availability["slo_type"], availability["target"], availability["requests_so_far"]) == ("availability", None, 100.0)


async def test_a_first_day_availability_proposal_starts_from_what_the_slo_would_count(heuristic_slo_agent, memory_telemetry_store):
    """10 hours: it serves 1,000 an hour and none fail; 50 of its calls out an hour fail. It started from
    every span's current 4.76% and proposed 94.5%, which nothing short of 5.5% failures would spend.
    (10,000 served: enough for the sample to support a critical-tier target, test_slo_proposal_sample_bound.)"""
    await seed_operation(history=False)
    await _hourly(memory_telemetry_store, [("SERVER", 1000.0, False), ("CLIENT", 50.0, True)], hours=10)

    analysis = await _analysis(heuristic_slo_agent, {"computed_error_rate": 5 / 105, "computed_span_count": 60.0})

    [proposal] = [p for p in analysis["proposals"] if p["type"] == "availability"]
    assert proposal["provisional"] is True
    assert proposal["baseline"] == 1.0
    assert proposal["target"] >= 0.999
    assert "based on 0 failed of 10,000 requests" in proposal["reasoning"]


async def test_a_first_day_operation_serving_everything_gets_an_availability_proposal(heuristic_slo_agent, memory_telemetry_store):
    """200 of its calls out fail an hour against 1,000 served, for 10 hours: every span's 16.7% is past
    the 10% at which nothing is proposed, so it got none."""
    await seed_operation(history=False)
    await _hourly(memory_telemetry_store, [("SERVER", 1000.0, False), ("CLIENT", 200.0, True)], hours=10)

    analysis = await _analysis(heuristic_slo_agent, {"computed_error_rate": 20 / 120, "computed_span_count": 60.0})

    [proposal] = [p for p in analysis["proposals"] if p["type"] == "availability"]
    assert proposal["baseline"] == 1.0


async def test_an_llms_first_day_card_reads_what_the_slo_would_count(heuristic_slo_agent, memory_telemetry_store, monkeypatch):
    """The LLM is given where the SLI is so far, and the card's figure comes from it, not from every
    span's 95.2%."""
    llm = _says({
        "service": SERVICE, "operation": OPERATION, "type": "availability", "target": 0.999, "baseline": 0.95,
        "headroom_pct": 1.0, "reasoning": "From the LLM",
    })
    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda *_a, **_k: llm)
    await seed_operation(history=False)
    await _hourly(memory_telemetry_store, [("SERVER", 1000.0, False), ("CLIENT", 50.0, True)], hours=10)

    analysis = await _analysis(heuristic_slo_agent, {"computed_error_rate": 5 / 105, "computed_span_count": 60.0})

    [asked] = [e for e in llm.analyze.call_args_list[0].kwargs["data"]["operations"] if e["operation"] == OPERATION]
    assert (asked["sli_error_rate"], asked["error_rate"]) == (0.0, pytest.approx(5 / 105))
    [proposal] = [p for p in analysis["proposals"] if p["type"] == "availability"]
    assert proposal["baseline"] == 1.0


async def test_a_first_day_proposal_rechecked_starts_from_what_the_slo_would_count(heuristic_slo_agent, memory_telemetry_store):
    """A card made with no figure is re-checked on the next run, from today's data: that's where the
    SLI is so far too, not every span's 4.76%, which made it 94.5%. 10,000 served: its sample supports a
    critical-tier target (test_slo_proposal_sample_bound.py)."""
    await seed_operation(history=False)
    await _hourly(memory_telemetry_store, [("SERVER", 1000.0, False), ("CLIENT", 50.0, True)], hours=10)
    await storage.record_metrics(SERVICE, OPERATION, {"computed_error_rate": 5 / 105, "computed_span_count": 60.0})
    proposal = SloProposal(
        id=str(ULID()), agent_id="slo-agent", service_name=SERVICE, operation_name=OPERATION,
        slo_type=SloType.AVAILABILITY, proposed_target=0.945, reasoning="From every span",
        observed_baseline=1 - 5 / 105, headroom_pct=0.8, created_at=datetime.now(timezone.utc) - timedelta(hours=2),
        provisional=True, data_hours=8.0,
    )
    await storage.save_slo_proposal(proposal)

    await heuristic_slo_agent.run_cycle()

    stored = await storage.get_slo_proposal(proposal.id)
    assert stored.rechecked_at is not None
    assert stored.observed_baseline == 1.0
    assert stored.proposed_target >= 0.999


async def test_an_operation_that_stopped_serving_gets_no_proposal_and_says_why(heuristic_slo_agent, memory_telemetry_store):
    """It served at 50 ms from 14 to 8 days ago; since then only calls out under its name, 100 an hour at
    900 ms, 5 failed. Its SLO would count nothing over the week, so there is nothing it serves to propose
    from. Every span's current values stood in: 94.5% and 968 ms, "based on normal p99 of 900 ms", not
    provisional."""
    await seed_operation(history=False)
    await _hourly(memory_telemetry_store, [("SERVER", 100.0, False, 50.0)], hours=144, first=192)
    await _hourly(memory_telemetry_store, [("CLIENT", 95.0, False, 900.0), ("CLIENT", 5.0, True, 900.0)], hours=190)

    analysis = await _analysis(
        heuristic_slo_agent, {"computed_latency_p99_ms": 900.0, "computed_error_rate": 0.05, "computed_span_count": 600.0},
    )

    assert analysis["proposals"] == []
    reason = "it served no requests in the last 7 days, so there is nothing to base a target on."
    assert analysis["skipped_proposals"] == [
        {"service": SERVICE, "operation": OPERATION, "target": None, "slo_type": None, "reason": reason},
    ]
    actions = await heuristic_slo_agent.decide(analysis)
    [skip] = [a for a in actions if a.action_type == "skip_slo_proposal"]
    assert skip.description == f"No SLO proposed for {OPERATION} on {SERVICE}: {reason}"
    assert await storage.list_slo_proposals("pending") == []


@pytest.mark.parametrize("days,stopped", [(6, True), (9, False)])
async def test_the_days_an_operation_that_stopped_serving_is_read_over_are_the_days_it_says(
    heuristic_slo_agent, memory_telemetry_store, monkeypatch, days, stopped,
):
    """The week is BASELINE_WINDOW_DAYS, read and said: over 6 days it served nothing, and says "6 days";
    over 9 its last requests, 8 days ago, are in what's read, so it didn't stop serving."""
    monkeypatch.setattr(slo_agent_module, "BASELINE_WINDOW_DAYS", days)
    await seed_operation(history=False)
    await _hourly(memory_telemetry_store, [("SERVER", 100.0, False, 50.0)], hours=144, first=192)
    await _hourly(memory_telemetry_store, [("CLIENT", 95.0, False, 900.0), ("CLIENT", 5.0, True, 900.0)], hours=190)

    analysis = await _analysis(
        heuristic_slo_agent, {"computed_latency_p99_ms": 900.0, "computed_error_rate": 0.05, "computed_span_count": 600.0},
    )

    reasons = [skip["reason"] for skip in analysis["skipped_proposals"]]
    if stopped:
        assert reasons == [f"it served no requests in the last {days} days, so there is nothing to base a target on."]
    else:
        assert not any("served no requests" in reason for reason in reasons)


async def test_an_operation_that_stopped_serving_gets_no_proposal_where_the_sdk_states_its_baselines(
    heuristic_slo_agent, memory_telemetry_store,
):
    """The same operation, with no server baselines and the AgentTel SDK stating both, 0.1% and 60 ms: it
    has a normal for each type, so nothing read where its SLI was, and it was proposed for, 99.89% and
    65 ms, as if it served. Whether it stopped serving is read for every operation proposed for."""
    await seed_operation(history=False)
    await _hourly(memory_telemetry_store, [("SERVER", 100.0, False, 50.0)], hours=144, first=192)
    await _hourly(memory_telemetry_store, [("CLIENT", 95.0, False, 900.0), ("CLIENT", 5.0, True, 900.0)], hours=190)

    analysis = await _analysis(
        heuristic_slo_agent,
        {"latency_p99_ms": 900.0, "error_rate": 0.05, "baseline_error_rate": 0.001, "baseline_latency_p99_ms": 60.0,
         "computed_span_count": 600.0},
        server_baselines=False,
    )

    assert analysis["proposals"] == []
    assert analysis["skipped_proposals"] == [{
        "service": SERVICE, "operation": OPERATION, "target": None, "slo_type": None,
        "reason": "it served no requests in the last 7 days, so there is nothing to base a target on.",
    }]


async def test_an_operation_serving_with_the_sdks_baselines_proposes_from_them_as_before(
    heuristic_slo_agent, memory_telemetry_store,
):
    """Read now for whether it stopped serving, an operation with normals that serves proposes as it did:
    from the SDK's 0.1%, and no latency target, the cap of twice its 60 ms leaving nothing of 400 ms."""
    await seed_operation(history=False)
    await _hourly(memory_telemetry_store, [("SERVER", 98.0, False, 400.0), ("SERVER", 2.0, True, 400.0)], hours=10)

    analysis = await _analysis(
        heuristic_slo_agent,
        {"latency_p99_ms": 900.0, "error_rate": 0.05, "baseline_error_rate": 0.001, "baseline_latency_p99_ms": 60.0,
         "computed_span_count": 600.0},
        server_baselines=False,
    )

    assert [(p["type"], p["baseline"], p["target"]) for p in analysis["proposals"]] == [("availability", 0.999, 0.998)]
    assert [(s["slo_type"], s["target"]) for s in analysis["skipped_proposals"]] == [("latency", 120.0)]  # the cap: 2 x 60 ms


def test_a_baseline_week_is_the_hours_the_server_reads():
    """The hour holding now − 7 days, whole, through the hour going on: the server's series starts at
    its step. The SLI's week left out both, so its median could fall on another hour."""
    now = datetime(2026, 11, 1, 12, 40, tzinfo=timezone.utc)
    hour = timedelta(hours=1)
    first, last = datetime(2026, 10, 25, 12, tzinfo=timezone.utc), datetime(2026, 11, 1, 12, tzinfo=timezone.utc)

    assert baseline_window(now) == (now - timedelta(days=7), now)
    assert [in_baseline_week(at, now) for at in (first - hour, first, last, last + hour)] == [False, True, True, False]


def test_a_baseline_is_the_median_of_the_hours_with_requests_once_a_day_has_them():
    """As the sketch aggregator has always taken it: an even count takes the mean of the two middle hours."""
    at = datetime(2026, 11, 1, tzinfo=timezone.utc)

    def hours(count: int, *, total: float = 100.0, errors: float = 0.0, p99: float | None = 100.0) -> list[SliBucket]:
        return [SliBucket(start=at, total=total, errors=errors, latency_p99_ms=p99) for _ in range(count)]

    assert hourly_baselines(hours(23)) == {}
    assert hourly_baselines(hours(24) + hours(50, total=0.0, p99=None)) == {"error_rate": 0.0, "latency_p99_ms": 100.0}
    assert hourly_baselines(hours(12, errors=1.0) + hours(12, errors=3.0, p99=200.0)) == {
        "error_rate": pytest.approx(0.02), "latency_p99_ms": 150.0,
    }
    assert hourly_baselines(hours(13, p99=None) + hours(23)) == {"error_rate": 0.0}  # 23 hours with a p99


@pytest.mark.parametrize("placed", ["every hour from 90 minutes ago", "with the hour going on"])
async def test_a_pure_server_operations_proposals_are_the_same_as_before(placed, heuristic_slo_agent, memory_telemetry_store, monkeypatch):
    """Only SERVER spans, so the SLI counts every span: its normals must be the server's figures, and
    every proposal figure what it was before the entry-span rule, when they were. 8 days, 12 hours a day at a p99 of
    about 100 ms and 1 failure in 1,000, and 12 at about 200 ms and 3 failures: an even split, where a
    median of an even count of hours is the mean of the middle two, a value no hour had, so one hour
    more or less moves it by half.

    With the spans ending every hour from 90 minutes ago, the server can read
    199.6 ms where the SLI's week, which leaves out the hour holding a week ago, reads 149.7 ms (or the
    other way round, in the second half of an hour). Here, with spans in the hour going on too, the
    server reads 169 hours, 85 of the first kind: about 100 ms and 0.1%. The SLI's week left out its
    first hour and the one going on: 167 hours, 84 of the second kind, about 200 ms and 0.3%."""
    await seed_operation(history=False)
    now = datetime.now(timezone.utc)
    on_the_hour = now.replace(minute=0, second=0, microsecond=0)
    if placed == "every hour from 90 minutes ago":
        ends = [(h, now - timedelta(hours=h, minutes=30)) for h in range(1, 193)]
    else:
        ends = [(h, on_the_hour - timedelta(hours=h) + (now - on_the_hour) / 2) for h in range(192)]  # never after now
    spans = []
    for h, end in ends:
        quiet = h % 24 < 12
        spans += [
            _span(OPERATION, end, 979.0 if quiet else 977.0, kind="SERVER", ms=80.0),
            _span(OPERATION, end, 20.0, kind="SERVER", ms=100.0 if quiet else 200.0),
            _span(OPERATION, end, 1.0 if quiet else 3.0, kind="SERVER", error=True, ms=80.0),
        ]
    await memory_telemetry_store.write_spans(get_tenant_id(), spans)
    current = {"computed_latency_p99_ms": 150.0, "computed_error_rate": 0.002, "computed_span_count": 600.0}

    now_analysis = await _analysis(heuristic_slo_agent, current)
    server = await storage.get_metrics(SERVICE, OPERATION)
    # Before the entry-span rule the server's baselines were a proposal's normals: nothing replaced them.
    monkeypatch.setattr(slo_agent_module, "_with_sli_normals", lambda *_args: None)
    heuristic_slo_agent._last_fingerprint_by_tenant.clear()
    before = await heuristic_slo_agent.reason(await heuristic_slo_agent.observe())

    by_type = {p["type"]: p for p in now_analysis["proposals"]}
    assert set(by_type) == {"availability", "latency"}
    assert by_type["latency"]["baseline"] == server["computed_baseline_latency_p99_ms"]
    assert by_type["availability"]["baseline"] == pytest.approx(1 - server["computed_baseline_error_rate"])
    if placed == "with the hour going on":
        assert server["computed_baseline_latency_p99_ms"] == pytest.approx(100.0, rel=0.01)
        assert server["computed_baseline_error_rate"] == pytest.approx(0.001)
    # The hours of data are to 0.0001 h (0.36 s), so they move on between the two looks; nothing else may differ
    def without_hours(analysis: dict) -> list[dict]:
        return [{k: v for k, v in p.items() if k != "data_hours"} for p in analysis["proposals"]]

    assert without_hours(now_analysis) == without_hours(before)
    for first, second in zip(now_analysis["proposals"], before["proposals"]):
        assert 0 <= second["data_hours"] - first["data_hours"] < 0.1
    assert now_analysis.get("skipped_proposals") == before.get("skipped_proposals")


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
