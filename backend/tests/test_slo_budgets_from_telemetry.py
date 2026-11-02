"""SLO budgets, burn alerts and SLO pages read from the telemetry store (runtime PR b2).

    spans (in-memory telemetry store) ──▶ platform/slo ──▶ budget · alerts · charts
                                              ▲
                     correction windows ──────┘ (their requests and errors removed)

Each test writes weighted spans with ``write_traffic`` and checks what the
agent, the API or a tool reports.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from ulid import ULID

from agenttel_server.agents.registry import agent_registry
from agenttel_server.agents.slo import SloAgent
from agenttel_server.agents.slo.tools import BurnRateHistoryInput, _tool_get_burn_rate_history
from agenttel_server.data.storage import storage
from agenttel_server.models.capabilities import ToolCallContext
from agenttel_server.models.service import Service
from agenttel_server.models.slo import SloBudget, SloDefinition, SloProposal, SloType
from agenttel_server.models.telemetry_store import RetentionSettings
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.slo.measure import measure_slos
from tests.sli_traffic import write_history, write_traffic

SERVICE, OPERATION = "checkout", "POST /pay"


async def _slo(
    slo_type: SloType = SloType.AVAILABILITY, target: float = 0.999, service_name: str = SERVICE, **extra,
) -> SloDefinition:
    slo = SloDefinition(
        id=str(uuid.uuid4()), name=f"{service_name}-{slo_type.value}", service_name=service_name,
        operation_name=OPERATION, slo_type=slo_type, target=target, **extra,
    )
    await storage.save_slo(slo)
    return slo


def _ago(**delta) -> datetime:
    return datetime.now(timezone.utc) - timedelta(**delta)


@pytest.fixture
def slo_agent():
    registered_here = agent_registry.get("slo-agent") is None
    if registered_here:
        agent_registry.register(SloAgent())
    yield agent_registry.get("slo-agent")
    if registered_here:
        agent_registry.unregister("slo-agent")


# --- multiwindow burn alerts -----------------------------------------------------------


async def test_a_sustained_fast_burn_pages(memory_telemetry_store):
    slo = await _slo()
    for minutes in range(2, 60, 5):  # 2% errors all hour: 20x the allowed 0.1%
        await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=20, at=_ago(minutes=minutes))

    alerts = (await measure_slos(get_tenant_id(), [slo]))[slo.id].alerts

    assert alerts[0]["severity"] == "critical"
    assert alerts[0]["long_burn_rate"] == pytest.approx(20.0)
    assert alerts[0]["projected_exhaustion_hours"] is not None


async def test_a_spike_that_has_stopped_does_not_page(memory_telemetry_store):
    """The short window is the reset: a burst 40 minutes ago with clean traffic
    since keeps the hour hot but the last 5 minutes clean, so nothing pages."""
    slo = await _slo()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=500, at=_ago(minutes=40))
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, at=_ago(minutes=2))

    alerts = (await measure_slos(get_tenant_id(), [slo]))[slo.id].alerts

    assert "critical" not in {a["severity"] for a in alerts}


async def test_a_latency_slo_alerts_on_requests_over_its_threshold(memory_telemetry_store):
    slo = await _slo(SloType.LATENCY, target=100.0)
    await write_history(memory_telemetry_store)
    for minutes in range(2, 60, 5):
        await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=100, latency_ms=2000.0, at=_ago(minutes=minutes))

    status = (await measure_slos(get_tenant_id(), [slo]))[slo.id]

    assert status.budget.burn_rate == pytest.approx(100.0)  # every request over it, 1% allowed
    assert status.budget.p99_ms == pytest.approx(2000.0, rel=0.025)
    assert status.alerts[0]["severity"] == "critical"


# --- no data (#143) ----------------------------------------------------------------------


async def test_no_traffic_is_no_data_and_never_alerts(memory_telemetry_store):
    availability, latency = await _slo(), await _slo(SloType.LATENCY, target=100.0)

    statuses = await measure_slos(get_tenant_id(), [availability, latency])

    for slo in (availability, latency):
        assert statuses[slo.id].budget.has_data is False
        assert statuses[slo.id].alerts == []


async def test_insights_show_silent_and_unmeasured_slos_as_no_data(client, slo_agent, memory_telemetry_store):
    await storage.save_service(Service(name=SERVICE))  # the agent only runs once services are discovered
    busy = await _slo(SloType.LATENCY, target=500.0)
    silent = await _slo(service_name="nobody-calls-this")
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=100, latency_ms=50.0)
    await slo_agent.observe()
    unmeasured = await _slo(target=0.99)  # created after the agent ran

    budgets = {b["slo_id"]: b for b in (await client.get("/api/agents/slo-agent/insights")).json()["data"]["budgets"]}

    assert budgets[busy.id]["has_data"] is True
    assert budgets[silent.id]["has_data"] is False
    assert budgets[unmeasured.id]["has_data"] is False


async def test_slo_list_reports_no_data(client, memory_telemetry_store):
    slo = await _slo()
    await storage.save_slo_budget((await measure_slos(get_tenant_id(), [slo]))[slo.id].budget)

    rows = (await client.get("/api/slos")).json()["data"]

    assert next(r for r in rows if r["id"] == slo.id)["budget_has_data"] is False


# --- correction windows (#109) -------------------------------------------------------------


async def test_a_correction_window_takes_its_errors_out_of_the_budget(client, memory_telemetry_store):
    slo = await _slo()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=100_000, errors=50, at=_ago(days=2))
    outage = _ago(hours=5)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1_000, errors=1_000, at=outage)

    before = (await measure_slos(get_tenant_id(), [slo]))[slo.id].budget
    assert before.budget_remaining == 0.0  # the outage spent more than the whole budget

    resp = await client.post(f"/api/slos/{slo.id}/correction-windows", json={
        "start": (outage - timedelta(minutes=10)).isoformat(),
        "end": (outage + timedelta(minutes=10)).isoformat(),
        "reason": "planned failover drill",
    })
    assert resp.status_code == 201, resp.text

    after = await storage.get_slo_budget(slo.id)  # recomputed by the API
    # 50 errors of 100,000 requests against 0.1% allowed: half the budget left
    assert after.budget_remaining == pytest.approx(0.5, abs=0.001)
    status = (await measure_slos(get_tenant_id(), [slo]))[slo.id]
    assert status.corrections_removed == 1


# --- SLO pages ---------------------------------------------------------------------------------


async def test_status_history_comes_from_hourly_sli(client, memory_telemetry_store):
    slo = await _slo()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, at=_ago(hours=5))
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=500, at=_ago(hours=2))

    data = (await client.get(f"/api/slos/{slo.id}/status-history?period=7d")).json()["data"]

    assert [s["status"] for s in data["segments"]] == ["healthy", "breached"]  # 50% errors: 500x burn
    assert data["summary"]["no_data_pct"] > 95  # two hours of seven days have traffic


async def test_status_history_is_503_when_the_store_is_down(client, memory_telemetry_store):
    slo = await _slo()
    memory_telemetry_store.available = False
    assert (await client.get(f"/api/slos/{slo.id}/status-history")).status_code == 503


async def test_a_tighter_target_empties_the_budget_with_no_forecast_to_read(client, memory_telemetry_store):
    slo = await _slo(target=0.99)
    for hours in range(1, 48):  # 0.5% errors: within 99%, over 99.9%
        await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=5, at=_ago(hours=hours, minutes=30))

    resp = await client.patch(f"/api/slos/{slo.id}", json={"target": 0.999, "reason": "tighten for launch"})

    assert resp.status_code == 200, resp.text
    assert "impact_forecast" not in resp.json()["data"]  # POST /api/slos/preview shows it before saving
    assert (await storage.get_slo_budget(slo.id)).budget_remaining == 0.0  # 5x burn under the new target


async def test_burn_sparklines_cover_the_last_day(client, slo_agent, memory_telemetry_store):
    """Hourly burn over the last day, each with the budget of the 30-day
    window ending at that hour (older traffic counts toward the budget)."""
    slo = await _slo()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=1, at=_ago(hours=3))
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=3000, at=_ago(hours=30))

    sparkline = (await client.get("/api/agents/slo-agent/insights")).json()["data"]["burn_sparklines"][slo.id]

    assert len(sparkline) == 1  # the 30-hours-ago traffic is outside the day; quiet hours are gaps
    assert sparkline[0]["burn_rate"] == pytest.approx(1.0)  # 0.1% errors against 0.1% allowed
    assert sparkline[0]["budget_remaining"] == pytest.approx(0.75)  # 1 error of 4,000 → a quarter used


async def test_accepting_a_proposal_measures_its_budget(client, memory_telemetry_store):
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=1000)
    proposal = SloProposal(
        id=str(ULID()), agent_id="slo-agent", service_name=SERVICE, operation_name=OPERATION,
        slo_type=SloType.AVAILABILITY, proposed_target=0.999, reasoning="r", observed_baseline=0.999,
        headroom_pct=10.0,
    )
    await storage.save_slo_proposal(proposal)

    slo_id = (await client.post(f"/api/slos/proposals/{proposal.id}/accept")).json()["data"]["id"]

    budget = await storage.get_slo_budget(slo_id)
    assert budget.has_data and budget.budget_remaining == 0.0  # not a made-up full budget


# --- the burn history tool ------------------------------------------------------------------------


async def test_the_burn_history_tool_reads_hourly_burn(memory_telemetry_store):
    slo = await _slo()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=3, at=_ago(hours=2))
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=1, at=_ago(minutes=10))
    context = ToolCallContext(tenant_id=get_tenant_id(), caller_agent_id="test")

    out = await _tool_get_burn_rate_history(BurnRateHistoryInput(slo_id=slo.id), context)

    assert [h.burn_rate for h in out.history] == [pytest.approx(3.0), pytest.approx(1.0)]
    by_service = await _tool_get_burn_rate_history(BurnRateHistoryInput(service=SERVICE), context)
    assert by_service.data_points == 2


# --- coverage --------------------------------------------------------------------------------------


async def test_a_budget_over_a_shorter_history_says_where_it_starts(memory_telemetry_store):
    slo = await _slo()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=1)
    await memory_telemetry_store.apply_retention(
        RetentionSettings(raw_days=7, minute_rollup_days=7, hourly_rollup_days=7),
    )

    status = (await measure_slos(get_tenant_id(), [slo]))[slo.id]

    assert status.covered_from is not None
    assert status.covered_from > _ago(days=8)
    assert status.budget.covered_from == status.covered_from  # saved with the budget


async def test_a_budget_over_the_whole_window_has_no_start(memory_telemetry_store):
    slo = await _slo()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=1, at=_ago(days=29, hours=23, minutes=30))
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=1)

    budget = (await measure_slos(get_tenant_id(), [slo]))[slo.id].budget

    assert budget.has_data and budget.covered_from is None


async def test_an_slo_younger_than_its_window_says_when_its_traffic_began(memory_telemetry_store):
    slo = await _slo()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=1, at=_ago(days=3))

    budget = (await measure_slos(get_tenant_id(), [slo]))[slo.id].budget

    assert _ago(days=3, minutes=2) < budget.covered_from < _ago(days=2, hours=23)


async def test_a_latency_budget_says_when_its_history_is_cut_short(memory_telemetry_store):
    slo = await _slo(SloType.LATENCY, target=500.0)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=100, latency_ms=50.0)
    await memory_telemetry_store.apply_retention(
        RetentionSettings(raw_days=7, minute_rollup_days=7, hourly_rollup_days=7),
    )

    budget = (await measure_slos(get_tenant_id(), [slo]))[slo.id].budget

    assert budget.has_data and budget.covered_from is not None


async def test_where_a_budget_starts_is_saved_and_served(client, slo_agent):
    """The SLO list, the budget endpoint and the agent's insights all say a budget
    covers a shorter history, so a 30-day budget over 7 days isn't read as 30."""
    slo = await _slo()
    since = _ago(days=7)
    await storage.save_slo_budget(SloBudget(slo_id=slo.id, budget_remaining=0.8, burn_rate=0.5, covered_from=since))

    assert (await storage.get_slo_budget(slo.id)).covered_from == since
    assert (await storage.get_all_slo_budgets())[slo.id].covered_from == since
    rows = (await client.get("/api/slos")).json()["data"]
    assert datetime.fromisoformat(next(r for r in rows if r["id"] == slo.id)["budget_covered_from"]) == since
    budget = (await client.get(f"/api/slos/{slo.id}/budget")).json()["data"]["budget"]
    assert datetime.fromisoformat(budget["covered_from"]) == since
    insights = (await client.get("/api/agents/slo-agent/insights")).json()["data"]["budgets"]
    assert datetime.fromisoformat(next(b for b in insights if b["slo_id"] == slo.id)["covered_from"]) == since


async def test_a_budget_over_the_whole_window_is_served_without_a_start(client):
    slo = await _slo()
    await storage.save_slo_budget(SloBudget(slo_id=slo.id, budget_remaining=0.8, burn_rate=0.5))

    rows = (await client.get("/api/slos")).json()["data"]
    assert next(r for r in rows if r["id"] == slo.id)["budget_covered_from"] is None
    assert (await client.get(f"/api/slos/{slo.id}/budget")).json()["data"]["budget"]["covered_from"] is None


async def test_a_composite_slo_leaves_out_a_child_with_no_data(client):
    measured, silent = await _slo(), await _slo(SloType.LATENCY, target=300.0)
    await storage.save_slo_budget(SloBudget(slo_id=measured.id, budget_remaining=0.4, burn_rate=1.2))
    await storage.save_slo_budget(SloBudget(slo_id=silent.id, budget_remaining=1.0, burn_rate=0.0, has_data=False))

    resp = await client.post("/api/slos/composite", json={
        "name": "checkout journey", "service_name": SERVICE,
        "child_slis": [{"slo_id": measured.id, "weight": 0.5}, {"slo_id": silent.id, "weight": 0.5}],
    })

    assert resp.status_code in (200, 201), resp.text
    budget = resp.json()["data"]["budget"]
    assert [c["slo_id"] for c in budget["child_budgets"]] == [measured.id]  # not a made-up 100 %
    assert budget["worst_child_budget"] == 0.4
