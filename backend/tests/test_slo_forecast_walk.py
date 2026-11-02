"""When a budget runs out, from what's in the window: walked forward an hour at a time.

    window by the hour ─▶ take off the hour leaving, add one at the firing row's burn and volume
                       ─▶ stop when bad / total reaches 1 − objective

The window rolls, so a fresh burst leaves nothing old behind it, and an old burst gives its budget
back. Each case here is checked against the window run forward by arithmetic alone.
"""

from __future__ import annotations

import math
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agenttel_server.agents.coordinator import AgentMessage
from agenttel_server.agents.error_budget import agent as agent_module
from agenttel_server.agents.error_budget.agent import ErrorBudgetAgent
from agenttel_server.agents.error_budget.forecasting import service_forecast
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentConfig, AgentStatus
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import CorrectionWindow, SloBudget, SloDefinition, SloType
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.slo.measure import measure_slos
from agenttel_server.platform.slo.windows import Counts, WindowWalk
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


async def test_a_slo_whose_hours_cant_be_read_keeps_its_last_budget_alone(memory_telemetry_store, monkeypatch):
    broken = await _slo(SloType.AVAILABILITY, service="broken")
    fine = await _slo(SloType.AVAILABILITY, service="fine")
    for slo in (broken, fine):
        await _traffic(memory_telemetry_store, _burst(0.836, -96, 1.05), SloType.AVAILABILITY, service=slo.service_name)
    real = memory_telemetry_store.sli_series

    async def spy(tenant, keys, *args, **kwargs):
        if any(k.service_name == "broken" for k in keys):
            raise RuntimeError("no")
        return await real(tenant, keys, *args, **kwargs)

    monkeypatch.setattr(memory_telemetry_store, "sli_series", spy)
    statuses = await measure_slos(get_tenant_id(), [broken, fine])

    assert set(statuses) == {fine.id}
    assert statuses[fine.id].budget.exhaustion_hours is not None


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
    assert words in freeze.description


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
