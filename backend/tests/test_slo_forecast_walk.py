"""When a budget runs out, from what's in the window: walked forward an hour at a time.

    window by the hour ─▶ take off the hour leaving, add one at the firing row's burn and volume
                       ─▶ stop when bad / total reaches 1 − objective

The window rolls, so a fresh burst leaves nothing old behind it, and an old burst gives its budget
back. Each case here is checked against the window run forward by arithmetic alone.
"""

from __future__ import annotations

import logging
import math
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agenttel_server.agents.coordinator import AgentMessage
from agenttel_server.agents.error_budget import agent as agent_module
from agenttel_server.agents.error_budget.agent import ErrorBudgetAgent
from agenttel_server.agents.error_budget.forecasting import forecast_exhaustion, service_forecast
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentConfig, AgentStatus
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import CorrectionWindow, SloBudget, SloDefinition, SloType
from agenttel_server.models.telemetry_store import SpanRecord
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.slo.measure import measure_slos
from agenttel_server.platform.slo.reads import hourly_counts, recent_volume
from agenttel_server.platform.slo.windows import Counts, WindowWalk
from agenttel_server.platform.telemetry_store import (
    TelemetryQueryLimitError,
    TelemetryStoreUnavailableError,
)
from tests.sli_traffic import write_traffic

OBJECTIVE = 0.99
ALLOWED = 1 - OBJECTIVE
HOURS = 720
SERVICE, OPERATION = "walked", "GET /x"
Burn = Callable[[float], float]


def _step(before: float, burn: float, held: int = 72) -> Burn:
    return lambda h: burn if h >= -held else before


def _burst(share: float, at: float, then: float, held: int = 72) -> Burn:
    """``share`` of the window's budget over the hours from ``at``, clean otherwise, ``then`` lately."""
    hours = math.ceil(share * HOURS / 95)
    return lambda h: then if h >= -held else (share * HOURS / hours if at <= h < at + hours else 0.0)


def _steady(_h: float) -> float:
    return 12_000.0


def _ran_forward(burn: Burn, volume: Callable[[float], float], start: float) -> float:
    """Hours until the budget is really spent, running the window forward by arithmetic."""
    total = bad = 0.0
    hours = [(volume(h + 0.5) if h >= start else 0.0) for h in range(-HOURS, HOURS)]
    bads = [min(1.0, burn(h + 0.5) * ALLOWED) * hours[h + HOURS] for h in range(-HOURS, HOURS)]
    for i in range(2 * HOURS):
        total += hours[i]
        bad += bads[i]
        if i >= HOURS:
            total -= hours[i - HOURS]
            bad -= bads[i - HOURS]
        if i >= HOURS - 1 and total > 0 and bad / total >= ALLOWED:
            return float(i - HOURS + 1)
    raise AssertionError("it never ran out")


def _walked(burn: Burn, volume: Callable[[float], float], start: float, row_hours: int = 72) -> float:
    leaving = []
    for h in range(-HOURS, 0):
        total = volume(h + 0.5) if h >= start else 0.0
        leaving.append(Counts(total, min(1.0, burn(h + 0.5) * ALLOWED) * total))
    window = Counts(sum(c.total for c in leaving), sum(c.bad for c in leaving))
    row_volume = sum(c.total for c in leaving[-row_hours:]) / row_hours
    row_burn = sum(c.bad for c in leaving[-row_hours:]) / sum(c.total for c in leaving[-row_hours:]) / ALLOWED
    left = WindowWalk(window, leaving, OBJECTIVE).hours_left(row_burn, row_volume)
    assert left is not None
    return left


@pytest.mark.parametrize(("burn", "volume", "start", "real"), [
    pytest.param(_burst(0.836, -96, 1.05), _steady, -HOURS, 41, id="fresh burst, 5.9% left at 1.05"),
    pytest.param(_burst(0.88, -96, 1.02), _steady, -HOURS, 13, id="fresh burst, 1.8% left at 1.02"),
    pytest.param(_burst(0.704, -96, 1.2), _steady, -HOURS, 106, id="fresh burst, 17.6% left at 1.2"),
    pytest.param(_step(0.5, 1.2), _steady, -120, 48, id="an operation 5 days old, 7.9% left at 1.2"),
    pytest.param(_burst(0.748, -HOURS + 18, 1.5), _steady, -HOURS, 408, id="old burst rolls off in a day, 10.2% left at 1.5"),
    pytest.param(_step(0.93, 1.03), _steady, -HOURS, 432, id="a step 72 h ago, 6% left at 1.03"),
    pytest.param(_step(0.5, 1.2), lambda h: 12_000.0 if h >= -72 else 1_200.0, -HOURS, 72, id="volume x10 in the last 72 h"),
    pytest.param(_step(0.9, 1.5), lambda h: 1_200.0 if h >= -72 else 12_000.0, -HOURS, 408, id="volume /10 in the last 72 h"),
])
def test_the_walk_lands_where_the_window_really_runs_out(burn, volume, start, real):
    ran = _ran_forward(burn, volume, start)
    assert ran == pytest.approx(real, rel=0.05)  # the table this was found on
    assert _walked(burn, volume, start) == pytest.approx(ran, abs=max(1.5, ran * 0.02))


async def _traffic(store, burn: Burn, slo_type: SloType, *, start: float = -HOURS, per_hour: float = 12_000.0, service=SERVICE) -> None:
    now = datetime.now(timezone.utc)
    for h in range(int(start), 0):
        bad = min(1.0, burn(h + 0.5) * ALLOWED) * per_hour
        at = now + timedelta(hours=h + 0.5)
        if slo_type == SloType.AVAILABILITY:
            await write_traffic(store, service, OPERATION, requests=per_hour, errors=bad, at=at)
        else:
            await write_traffic(store, service, OPERATION, requests=per_hour - bad, latency_ms=100.0, at=at)
            if bad:
                await write_traffic(store, service, OPERATION, requests=bad, latency_ms=900.0, at=at)


async def _slo(slo_type: SloType, *, service=SERVICE, first_days: int = 60) -> SloDefinition:
    now = datetime.now(timezone.utc)
    await storage.save_service(Service(name=service, first_seen=now - timedelta(days=first_days), last_seen=now))
    await storage.save_operation(Operation(name=OPERATION, service_name=service, last_seen=now))
    slo = SloDefinition(
        id=str(uuid.uuid4()), name=f"{service} {slo_type.value}", service_name=service, operation_name=OPERATION, slo_type=slo_type,
        target=OBJECTIVE if slo_type == SloType.AVAILABILITY else 300.0,
    )
    await storage.save_slo(slo)
    return slo


@pytest.mark.parametrize("slo_type", [SloType.AVAILABILITY, SloType.LATENCY])
async def test_a_fresh_burst_is_critical_for_either_kind(slo_type, memory_telemetry_store):
    await _traffic(memory_telemetry_store, _burst(0.836, -96, 1.05), slo_type)
    slo = await _slo(slo_type)

    budget = (await measure_slos(get_tenant_id(), [slo]))[slo.id].budget

    assert budget.firing_alert and 0.04 < budget.budget_remaining < 0.08
    assert budget.exhaustion_hours == pytest.approx(41, abs=4)  # not 16 days
    assert budget.firing_alert["projected_exhaustion_hours"] == budget.exhaustion_hours


async def test_spent_reads_0_and_no_row_reads_no_forecast_with_no_extra_read(memory_telemetry_store, monkeypatch):
    spent, quiet = await _slo(SloType.AVAILABILITY, service="spent"), await _slo(SloType.AVAILABILITY, service="quiet")
    await _traffic(memory_telemetry_store, lambda h: 1.2, SloType.AVAILABILITY, service="spent", start=-96)
    await _traffic(memory_telemetry_store, lambda h: 0.5, SloType.AVAILABILITY, service="quiet", start=-96)
    reads = []
    real = memory_telemetry_store.sli_series

    async def spy(*args, **kwargs):
        reads.append(args)
        return await real(*args, **kwargs)

    monkeypatch.setattr(memory_telemetry_store, "sli_series", spy)
    statuses = await measure_slos(get_tenant_id(), [spent, quiet])

    assert statuses[spent.id].budget.exhaustion_hours == 0.0
    assert statuses[quiet.id].budget.exhaustion_hours is None
    assert reads == []


async def test_only_firing_slos_are_read_batched_and_with_no_percentile(memory_telemetry_store, monkeypatch):
    firing = [await _slo(SloType.AVAILABILITY, service=f"s{i}") for i in range(2)]
    quiet = await _slo(SloType.AVAILABILITY, service="quiet")
    for slo in firing:
        await _traffic(memory_telemetry_store, _burst(0.836, -96, 1.05), SloType.AVAILABILITY, service=slo.service_name)
    await _traffic(memory_telemetry_store, lambda h: 0.2, SloType.AVAILABILITY, service="quiet", start=-96)
    reads = []
    real = memory_telemetry_store.sli_series

    async def spy(tenant, keys, *args, **kwargs):
        reads.append((sorted(k.service_name for k in keys), kwargs.get("with_p99"), kwargs.get("with_latency")))
        return await real(tenant, keys, *args, **kwargs)

    monkeypatch.setattr(memory_telemetry_store, "sli_series", spy)
    await measure_slos(get_tenant_id(), [*firing, quiet])

    assert reads == [(["s0", "s1"], False, False)]


async def test_a_latency_slo_reads_its_histograms_a_key_at_a_time_with_no_percentile(memory_telemetry_store, monkeypatch):
    firing = [await _slo(SloType.LATENCY, service=f"s{i}") for i in range(2)]
    for slo in firing:
        await _traffic(memory_telemetry_store, _burst(0.836, -96, 1.05), SloType.LATENCY, service=slo.service_name)
    reads = []
    real = memory_telemetry_store.sli_series

    async def spy(tenant, keys, *args, **kwargs):
        reads.append((sorted(k.service_name for k in keys), kwargs.get("with_p99"), kwargs.get("with_latency")))
        return await real(tenant, keys, *args, **kwargs)

    monkeypatch.setattr(memory_telemetry_store, "sli_series", spy)
    await measure_slos(get_tenant_id(), firing)

    assert (["s0"], False, True) in reads and (["s1"], False, True) in reads
    assert all(len(names) == 1 for names, *_ in reads)


async def test_it_counts_what_the_budget_counts_with_a_correction_taken_out(memory_telemetry_store):
    """An old burst under a correction doesn't come back as giving budget back when it leaves."""
    burn = _burst(0.5, -HOURS + 24, 3.0)
    await _traffic(memory_telemetry_store, burn, SloType.AVAILABILITY)
    slo = await _slo(SloType.AVAILABILITY)
    plain = (await measure_slos(get_tenant_id(), [slo]))[slo.id].budget
    now = datetime.now(timezone.utc)
    await storage.create_correction_window(CorrectionWindow(
        id=str(uuid.uuid4()), slo_id=slo.id, start=now - timedelta(hours=HOURS - 24), end=now - timedelta(hours=HOURS - 40),
        reason="planned", created_by="test",
    ))

    corrected = (await measure_slos(get_tenant_id(), [slo]))[slo.id].budget

    assert corrected.budget_remaining > plain.budget_remaining + 0.3
    # 3x on a budget with no old burst in it: ran forward, nothing bad leaves but the 72 h row's own.
    leaving_nothing = corrected.budget_remaining * HOURS / 3.0
    assert corrected.exhaustion_hours == pytest.approx(leaving_nothing, rel=0.05)
    assert plain.exhaustion_hours is not None


async def _failing_read_after(store, monkeypatch, burn: Burn, saved_hours: float | None) -> SloBudget:
    slo = await _slo(SloType.AVAILABILITY)
    await _traffic(store, burn, SloType.AVAILABILITY)
    budget = (await measure_slos(get_tenant_id(), [slo]))[slo.id].budget
    await storage.save_slo_budget(budget.model_copy(update={"exhaustion_hours": saved_hours if saved_hours is not None else budget.exhaustion_hours}))

    async def fails(*_args, **_kwargs):
        raise RuntimeError("no")

    monkeypatch.setattr(store, "sli_series", fails)
    return (await measure_slos(get_tenant_id(), [slo]))[slo.id].budget


async def test_a_failed_hourly_read_keeps_a_figure_sooner_than_the_even_window(memory_telemetry_store, monkeypatch):
    """A hang starting in this read turned 206 h into 354 h for as long as it lasted."""
    budget = await _failing_read_after(memory_telemetry_store, monkeypatch, _burst(0.836, -96, 1.05), None)

    assert budget.exhaustion_hours == pytest.approx(41, abs=4)
    assert budget.firing_alert["projected_exhaustion_hours"] == budget.exhaustion_hours


async def test_a_failed_hourly_read_doesnt_keep_a_figure_the_budget_has_passed(memory_telemetry_store, monkeypatch):
    budget = await _failing_read_after(memory_telemetry_store, monkeypatch, _burst(0.836, -96, 1.05), 5_000.0)

    assert budget.exhaustion_hours == pytest.approx(390, rel=0.1)  # as an even window reads this budget and burn


async def test_a_failed_hourly_read_doesnt_read_a_saved_0_as_spent(memory_telemetry_store, monkeypatch):
    budget = await _failing_read_after(memory_telemetry_store, monkeypatch, _burst(0.836, -96, 1.05), 0.0)

    assert budget.exhaustion_hours > 0


@pytest.mark.parametrize("failure", [RuntimeError("no"), TelemetryQueryLimitError("too much"), TelemetryStoreUnavailableError("down")])
async def test_a_failed_hourly_read_doesnt_take_the_alert_down(failure, memory_telemetry_store, monkeypatch, caplog):
    broken = await _slo(SloType.AVAILABILITY, service="broken")
    fine = await _slo(SloType.AVAILABILITY, service="fine")
    for slo in (broken, fine):
        await _traffic(memory_telemetry_store, _burst(0.836, -96, 1.05), SloType.AVAILABILITY, service=slo.service_name)
    real = memory_telemetry_store.sli_series

    async def spy(tenant, keys, *args, **kwargs):
        if any(k.service_name == "broken" for k in keys):
            raise failure
        return await real(tenant, keys, *args, **kwargs)

    monkeypatch.setattr(memory_telemetry_store, "sli_series", spy)
    with caplog.at_level(logging.WARNING, logger="agenttel_server.platform.slo.measure"):
        statuses = await measure_slos(get_tenant_id(), [broken, fine])

    alone = statuses[broken.id]
    assert alone.alerts and alone.budget.firing_alert and alone.budget.status == statuses[fine.id].budget.status
    assert alone.budget.budget_remaining == pytest.approx(statuses[fine.id].budget.budget_remaining, abs=0.001)
    # This cycle's estimate, as an even window reads, with the row's rate. Not a silence.
    left = alone.budget.budget_remaining
    assert alone.budget.exhaustion_hours == pytest.approx(left * HOURS / (1.05 - (1 - left)), rel=0.02)
    assert statuses[fine.id].budget.exhaustion_hours == pytest.approx(41, abs=4)
    assert any("takes its window as even" in r.getMessage() and broken.id in r.getMessage() for r in caplog.records)


async def test_a_store_gone_quiet_mid_cycle_isnt_read_slo_by_slo(memory_telemetry_store, monkeypatch):
    """Each read would wait out its timeout: 35 s for each firing SLO, one after another."""
    slos = [await _slo(SloType.AVAILABILITY, service=f"s{i}") for i in range(3)]
    for slo in slos:
        await _traffic(memory_telemetry_store, _burst(0.836, -96, 1.05), SloType.AVAILABILITY, service=slo.service_name)
    reads = []

    async def down(*args, **_k):
        reads.append(args)
        raise TelemetryStoreUnavailableError("down")

    async def not_answering():
        return SimpleNamespace(ok=False)

    monkeypatch.setattr(memory_telemetry_store, "sli_series", down)
    monkeypatch.setattr(memory_telemetry_store, "health", not_answering)

    statuses = await measure_slos(get_tenant_id(), slos)

    assert len(reads) == 1
    assert all(statuses[slo.id].alerts and statuses[slo.id].budget.exhaustion_hours for slo in slos)


async def test_a_failed_read_still_raises_the_alert_through_the_agent(memory_telemetry_store, monkeypatch):
    from agenttel_server.agents.slo import agent as slo_module
    from agenttel_server.agents.slo.agent import SloAgent

    def no_llm(*_a, **_k):
        raise RuntimeError("no LLM here")

    monkeypatch.setattr(slo_module, "get_provider_for_scope", no_llm)
    slo = await _slo(SloType.AVAILABILITY)
    await _traffic(memory_telemetry_store, _burst(0.836, -96, 1.05), SloType.AVAILABILITY)

    async def down(*_a, **_k):
        raise TelemetryStoreUnavailableError("down")

    monkeypatch.setattr(memory_telemetry_store, "sli_series", down)
    agent = SloAgent()
    agent.status, agent.config = AgentStatus.RUNNING, AgentConfig(policy="require-approval")
    actions = await agent.run_cycle()

    assert [a for a in actions if a.action_type == "burn_rate_alert" and a.params.get("slo_id") == slo.id]
    assert (await storage.get_slo_budget(slo.id)).firing_alert


async def test_what_if_reads_an_even_window_when_the_store_refuses_the_read_as_too_costly(client, memory_telemetry_store, monkeypatch):
    slo = await _slo(SloType.AVAILABILITY)
    await storage.save_slo_budget(SloBudget(slo_id=slo.id, budget_remaining=0.5, burn_rate=2.0, bad=50.0, total=10_000.0, allowed_bad=100.0))

    async def too_much(*_a, **_k):
        raise TelemetryQueryLimitError("too much")

    monkeypatch.setattr(memory_telemetry_store, "sli_series", too_much)
    resp = await client.post("/api/error-budget/what-if", json={"service": SERVICE, "assumed_error_rate": ALLOWED * 2})

    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["projected_exhaustion_hours"] == pytest.approx(240.0, abs=0.1)


async def test_the_agent_the_route_the_deploy_check_and_the_freeze_say_the_same(client, memory_telemetry_store, monkeypatch):
    def no_llm(*_a, **_k):
        raise RuntimeError("no LLM here")

    monkeypatch.setattr(agent_module, "get_provider_for_scope", no_llm)
    await _traffic(memory_telemetry_store, _burst(0.836, -96, 1.05), SloType.AVAILABILITY)
    slo = await _slo(SloType.AVAILABILITY)
    budget = (await measure_slos(get_tenant_id(), [slo]))[slo.id].budget
    await storage.save_slo_budget(budget)

    days = budget.exhaustion_hours / 24
    words = f"{slo.name}: Runs out in {days:.1f} days at the current burn"
    agent = ErrorBudgetAgent()
    agent.status, agent.config = AgentStatus.RUNNING, AgentConfig(policy="require-approval")

    observed = await agent.observe()
    [summary] = observed["service_summaries"]
    assert service_forecast(summary)["summary"] == words
    assert service_forecast(summary)["is_critical"] is True

    forecast = (await client.get(f"/api/error-budget/services/{SERVICE}/forecast")).json()["data"]
    assert (forecast["hours_to_exhaustion"], forecast["summary"], forecast["is_critical"]) == (budget.exhaustion_hours, words, True)

    answer = await agent._handle_can_deploy(AgentMessage(from_agent="t", to_agent=agent.id, query="can_deploy", params={"service": SERVICE}))
    assert words in answer["reason"]

    actions = [*await agent.run_cycle(), *await agent.run_cycle()]  # a zone goes red first, then it asks
    [freeze] = [a for a in actions if a.action_type == "enforce_deployment_freeze"]
    assert freeze.params["forecast"]["summary"] == words  # its request asks a question: the forecast rides with it


async def test_a_supposed_rate_walks_the_same_window(client, memory_telemetry_store):
    await _traffic(memory_telemetry_store, _burst(0.85, -96, 0.9), SloType.AVAILABILITY)
    slo = await _slo(SloType.AVAILABILITY)
    budget = (await measure_slos(get_tenant_id(), [slo]))[slo.id].budget
    await storage.save_slo_budget(budget)

    answer = (await client.post("/api/error-budget/what-if", json={"service": SERVICE, "assumed_error_rate": ALLOWED * 1.05})).json()["data"]

    # Nothing old leaves, so about the burn alone: not the 16 days an evenly spread window reads.
    assert answer["projected_exhaustion_hours"] == pytest.approx(budget.budget_remaining * HOURS / 1.05, rel=0.1)


async def test_the_saved_figure_is_what_the_service_reads():
    from agenttel_server.agents.error_budget.service_budgets import summarize

    slo = SloDefinition(id="s", name="n", service_name=SERVICE, slo_type=SloType.AVAILABILITY, target=OBJECTIVE)
    sb = summarize([slo], {"s": SloBudget(
        slo_id="s", budget_remaining=0.2, burn_rate=2.0, exhaustion_hours=12.5, firing_alert={"long_burn_rate": 2.0},
    )})[SERVICE]
    assert (sb.forecast_hours, sb.forecast_firing) == (12.5, True)
    assert service_forecast(vars(SimpleNamespace(**vars(sb))))["hours_until_exhaustion"] == 12.5


def _fine_spans(burn: Burn, volume: Callable[[float], float], *, now: datetime) -> list[SpanRecord]:
    """The window's traffic, an hour at a time, and 5 minutes at a time close to now."""
    spans = []
    h = -float(HOURS)
    while h < 0:
        step = 1.0 if h < -24 else 1 / 12
        mid = h + step / 2
        total = volume(mid) * step
        bad = min(1.0, burn(mid) * ALLOWED) * total
        at = now + timedelta(hours=mid)
        for weight, failed in ((total - bad, False), (bad, True)):
            if weight > 0:
                spans.append(SpanRecord(
                    trace_id=uuid.uuid4().hex, span_id=uuid.uuid4().hex[:16], parent_span_id="", service_name=SERVICE,
                    operation_name=OPERATION, start_time=at - timedelta(milliseconds=50), end_time=at, duration_ms=50.0,
                    status_code=2 if failed else 1, is_error=failed, sample_weight=weight, attributes={}, resource_attributes={},
                ))
        h += step
    return spans


async def _forecast(store, burn: Burn, volume: Callable[[float], float], corrected: tuple[float, float] | None = None) -> SloBudget:
    now = datetime.now(timezone.utc)
    await store.write_spans(get_tenant_id(), _fine_spans(burn, volume, now=now))
    slo = await _slo(SloType.AVAILABILITY)
    if corrected:
        await storage.create_correction_window(CorrectionWindow(
            id=str(uuid.uuid4()), slo_id=slo.id, start=now + timedelta(hours=corrected[0]), end=now + timedelta(hours=corrected[1]),
            reason="planned", created_by="test",
        ))
    return (await measure_slos(get_tenant_id(), [slo]))[slo.id].budget


def _nights(ratio: float, peak: float, trough_from: float) -> Callable[[float], float]:
    return lambda h: peak / ratio if ((h - trough_from) % 24) < 8 else peak


_OUTAGE: Burn = lambda h: 20.0 if h >= -1.5 else 0.3  # noqa: E731


async def test_a_correction_in_the_row_doesnt_read_as_a_lull(memory_telemetry_store):
    """Burn 8 for 8 h, 6 h of it corrected up to 35 minutes ago. Read 193 h, "8.0 days". Really spent at 26 h."""
    budget = await _forecast(memory_telemetry_store, lambda h: 8.0 if h >= -8 else 0.7, _steady, corrected=(-6.0, -35 / 60))

    assert budget.firing_alert
    assert budget.exhaustion_hours == pytest.approx(26, abs=3)


@pytest.mark.parametrize(("trough_from", "real"), [(-2.0, 30), (-6.0, 26)])
async def test_a_short_row_at_a_daily_trough_doesnt_project_the_trough(trough_from, real, memory_telemetry_store):
    """Traffic a tenth of its peak overnight, on a 1 h row. Read 148 h, "6.2 days"."""
    budget = await _forecast(memory_telemetry_store, _OUTAGE, _nights(10, 20_000.0, trough_from))

    assert budget.firing_alert["long_window_hours"] == 1.0
    assert budget.exhaustion_hours == pytest.approx(real, abs=8)


async def test_a_surge_keeps_its_own_rows_volume(memory_telemetry_store):
    """The week's mean alone is too long here: on a budget really gone in about 5.8 h."""
    budget = await _forecast(memory_telemetry_store, lambda h: 20.0 if h >= -3 else 0.3, lambda h: 6000.0 if h >= -3 else 2000.0)

    assert budget.firing_alert
    assert budget.exhaustion_hours == pytest.approx(5.8, abs=0.8)


async def test_a_lasting_drop_reads_too_soon_on_purpose(memory_telemetry_store):
    """A tenth of the traffic from 2 h ago, and it stays there: really 192 h. It reads the week's mean until
    the drop has left it, the safe direction, since nothing yet says the traffic won't come back."""
    budget = await _forecast(memory_telemetry_store, _OUTAGE, lambda h: 1200.0 if h >= -2 else 12_000.0)

    assert budget.firing_alert
    assert budget.exhaustion_hours == pytest.approx(26, abs=4)


async def test_steady_traffic_reads_the_same_either_way(memory_telemetry_store):
    budget = await _forecast(memory_telemetry_store, _OUTAGE, _steady)

    assert budget.exhaustion_hours == pytest.approx(24.5, abs=1.5)


def test_the_volume_is_a_mean_over_the_week():
    def hours(*totals) -> list[Counts]:
        return [Counts(float(total), 0.0) for total in totals]

    assert recent_volume(hours(9_999, *[100] * 168)) == 100.0
    assert recent_volume(hours(*[0] * 71, 100)) == 100.0  # a young key: nothing before its first request counts
    assert recent_volume([]) == 0.0
    assert recent_volume(hours(*([10_000] + [0] * 23) * 30)) == pytest.approx(10_000 / 24)  # an hour a day
    assert recent_volume(hours(*([12_000] * 8 + [200] * 16) * 30)) == pytest.approx((8 * 12_000 + 16 * 200) / 24)  # busy under half the day
    corrected = [Counts(100.0, 0.0)] * 120 + [Counts(0.0, 0.0, held=0.0)] * 48
    assert recent_volume(corrected) == 100.0  # what a correction took out isn't idle


@pytest.mark.parametrize(("quiet", "burn"), [(200.0, 20.0), (2_000.0, 20.0), (200.0, 8.0)])
async def test_a_row_firing_in_the_quiet_hours_reads_the_busy_ones_too(quiet, burn, memory_telemetry_store):
    """12k an hour for 8 h of the day, read 16 hours on from them. A usual hour read as the quiet one: 12.9 days."""
    burning: Burn = lambda h: burn if h >= -7 else 0.5  # noqa: E731
    volume = lambda h: 12_000.0 if (h + 16) % 24 < 8 else quiet  # noqa: E731

    budget = await _forecast(memory_telemetry_store, burning, volume)

    assert budget.firing_alert
    assert budget.exhaustion_hours == pytest.approx(_ran_forward(burning, volume, -HOURS), rel=0.35)


async def test_a_job_that_runs_an_hour_a_day_reads_as_an_hour_a_day(memory_telemetry_store):
    """10k requests an hour a day, 3% failing for 3 runs, 70% left. Read 10.5 h as if every hour were that hour."""
    budget = await _forecast(memory_telemetry_store, lambda h: 3.0 if h >= -73 else 0.0, lambda h: 10_000.0 if (h + 2) % 24 < 1 else 0.0)

    assert budget.firing_alert
    assert budget.exhaustion_hours == pytest.approx(168, abs=25)


async def test_a_job_over_a_trickle_reads_the_same(memory_telemetry_store):
    budget = await _forecast(memory_telemetry_store, lambda h: 3.0 if h >= -73 else 0.0, lambda h: 10_000.0 if (h + 2) % 24 < 1 else 10.0)

    assert budget.firing_alert
    assert budget.exhaustion_hours == pytest.approx(168, abs=30)


async def test_a_long_correction_doesnt_read_as_idle(memory_telemetry_store):
    """Corrected for 4 days up to 35 minutes ago, at burn 8: nothing in the last 3 days to read a volume from."""
    budget = await _forecast(memory_telemetry_store, lambda h: 8.0 if h >= -98 else 0.7, _steady, corrected=(-96.0, -35 / 60))

    assert budget.firing_alert
    assert budget.exhaustion_hours == pytest.approx(25, abs=5)


async def test_a_surge_that_ended_reads_too_soon_on_purpose(memory_telemetry_store):
    """100x for 3 h two days ago, then steady at burn 8: really about 85 h. It's in the week's mean until it leaves."""
    budget = await _forecast(
        memory_telemetry_store, lambda h: 8.0 if h >= -6 else 0.0, lambda h: 100_000.0 if -51 <= h < -48 else 1_000.0,
    )

    assert budget.firing_alert
    assert 24 < budget.exhaustion_hours < 85


async def test_what_if_reads_the_busy_hours_too(client, memory_telemetry_store):
    await memory_telemetry_store.write_spans(
        get_tenant_id(), _fine_spans(lambda h: 2.0, lambda h: 12_000.0 if (h + 16) % 24 < 8 else 200.0, now=datetime.now(timezone.utc)),
    )
    slo = await _slo(SloType.AVAILABILITY)
    await storage.save_slo_budget((await measure_slos(get_tenant_id(), [slo]))[slo.id].budget)

    answer = (await client.post("/api/error-budget/what-if", json={"service": SERVICE, "assumed_error_rate": 0.2})).json()["data"]

    assert answer["projected_exhaustion_hours"] < 48 and answer["projected_is_critical"] is True


async def test_what_if_on_a_clean_service_says_when_a_supposed_rate_would_spend_it(client, memory_telemetry_store):
    """No bad requests in the window, and 5% failing against 1% allowed: 24 h here, not "doesn't run out"."""
    await _traffic(memory_telemetry_store, lambda h: 0.0, SloType.AVAILABILITY, start=-96)
    slo = await _slo(SloType.AVAILABILITY)
    await storage.save_slo_budget((await measure_slos(get_tenant_id(), [slo]))[slo.id].budget)

    answer = (await client.post("/api/error-budget/what-if", json={"service": SERVICE, "assumed_error_rate": 0.05})).json()["data"]

    assert answer["current_budget_remaining"] == 1.0
    # Nothing leaves yet, so 5t bad of 96 + t hours' requests reaches 1 at t = 24.
    assert answer["projected_exhaustion_hours"] == pytest.approx(24.0, abs=1.5)
    assert "doesn't run out" not in answer["summary"]


def test_a_full_budget_with_no_hours_runs_out_at_a_supposed_rate():
    forecast = forecast_exhaustion(1.0, 50.0, 30)
    assert forecast["hours_until_exhaustion"] == pytest.approx(14.4, abs=0.01)
    assert forecast["is_critical"] is True
    assert forecast_exhaustion(1.0, 0.5, 30)["summary"] == "At this rate the budget doesn't run out"


_A_JOB = lambda h: 10_000.0 if (h + 3) % 24 < 1 else 0.0  # noqa: E731
_BUSINESS_HOURS = lambda h: 2_000.0 if (h + 3) % 24 < 8 else 0.0  # noqa: E731


async def _corrected_slo(store, volume, *, burn=lambda h: 1.0, start: float, end: float, now=None):
    now = now or datetime.now(timezone.utc)
    await store.write_spans(get_tenant_id(), _fine_spans(burn, volume, now=now))
    slo = await _slo(SloType.AVAILABILITY)
    await storage.create_correction_window(CorrectionWindow(
        id=str(uuid.uuid4()), slo_id=slo.id, start=now + timedelta(hours=start), end=now + timedelta(hours=end),
        reason="planned", created_by="test",
    ))
    return slo, now


@pytest.mark.parametrize(("volume", "mean"), [(_A_JOB, 10_000 / 24), (_BUSINESS_HOURS, 2_000 / 3)])
async def test_a_keys_mean_is_its_own_with_most_of_the_week_corrected(volume, mean, memory_telemetry_store):
    """Idle hours under a correction go with the busy ones: left in, a job read a seventh of itself."""
    slo, now = await _corrected_slo(memory_telemetry_store, volume, start=-150.0, end=-6.0)

    assert recent_volume((await hourly_counts(get_tenant_id(), [slo], now))[slo.id]) == pytest.approx(mean, rel=0.05)


@pytest.mark.parametrize("days", [4, 5, 6])
async def test_a_job_under_a_long_correction_reads_as_the_job(days, memory_telemetry_store):
    budget = await _forecast(memory_telemetry_store, lambda h: 2.5 if h >= -30 else 0.8, _A_JOB, corrected=(-6.0 - 24 * days, -6.0))

    assert budget.firing_alert
    assert budget.exhaustion_hours == pytest.approx(46, abs=8)


async def test_a_correction_leaving_little_of_the_week_reads_further_back(memory_telemetry_store):
    """The few hours since it ended aren't the key's week: a job's one run in them would read as all day."""
    slo, now = await _corrected_slo(memory_telemetry_store, _A_JOB, start=-172.0, end=-4.0)

    assert recent_volume((await hourly_counts(get_tenant_id(), [slo], now))[slo.id]) == pytest.approx(10_000 / 24, rel=0.1)


@pytest.mark.parametrize("minute", [3, 8, 20])
async def test_an_hour_still_running_counts_as_the_part_that_has_passed(minute, memory_telemetry_store):
    """Corrected right up to this hour, and nothing older to read: a few minutes' requests over a whole
    hour read as a fraction of the traffic, and the forecast days too long."""
    now = datetime.now(timezone.utc).replace(minute=minute, second=0, microsecond=0) - timedelta(hours=1)
    await memory_telemetry_store.write_spans(get_tenant_id(), [
        SpanRecord(
            trace_id=uuid.uuid4().hex, span_id=uuid.uuid4().hex[:16], parent_span_id="", service_name=SERVICE,
            operation_name=OPERATION, start_time=at - timedelta(milliseconds=50), end_time=at, duration_ms=50.0,
            status_code=1, is_error=False, sample_weight=200.0, attributes={}, resource_attributes={},
        )
        for at in (now - timedelta(minutes=m, seconds=30) for m in range(180))
    ])
    slo = await _slo(SloType.AVAILABILITY)
    await storage.create_correction_window(CorrectionWindow(
        id=str(uuid.uuid4()), slo_id=slo.id, start=now - timedelta(hours=4), end=now.replace(minute=0),
        reason="planned", created_by="test",
    ))

    assert recent_volume((await hourly_counts(get_tenant_id(), [slo], now))[slo.id]) == pytest.approx(12_000.0, rel=0.05)


async def test_the_forecast_route_serves_the_saved_figure_when_the_hourly_read_costs_too_much(client, memory_telemetry_store, monkeypatch):
    budget = await _forecast(memory_telemetry_store, _step(0.5, 1.2), _steady)
    await storage.save_slo_budget(budget)
    assert budget.firing_alert

    async def too_expensive(*args, **kwargs):
        raise TelemetryQueryLimitError("too expensive")

    monkeypatch.setattr(memory_telemetry_store, "sli_series", too_expensive)

    response = await client.get(f"/api/error-budget/services/{SERVICE}/forecast")

    assert response.status_code == 200
    assert response.json()["data"]["hours_to_exhaustion"] == pytest.approx(budget.exhaustion_hours, abs=0.1)
