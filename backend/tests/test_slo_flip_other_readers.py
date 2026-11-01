"""The other readers of an SLO's budget, once latency is a real budget.

    insights rows ──▶ no data is null, never a full budget
    compliance report ──▶ no data counts neither way
    Error Budget forecasts ──▶ the tightest SLO's budget, burn and window, not the fastest SLO's
    audit and Report note ──▶ the objective an edit started from
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents.coordinator import AgentMessage
from agenttel_server.agents.error_budget import ErrorBudgetAgent
from agenttel_server.agents.error_budget.service_budgets import summarize
from agenttel_server.agents.registry import agent_registry
from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.agents.slo.reports import generate_compliance_report
from agenttel_server.data.storage import storage
from agenttel_server.models.audit import AuditQuery
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import SloBudget, SloDefinition, SloProposal, SloType
from agenttel_server.platform.telemetry_store.series import HOUR, MINUTE, floor_to
from tests.sli_traffic import OPERATION, SERVICE, write_traffic


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _slo(slo_type: SloType = SloType.LATENCY, target: float = 300.0, operation: str = OPERATION, **fields: object) -> SloDefinition:
    slo = SloDefinition(
        id=str(uuid.uuid4()), name=f"{slo_type.value}-{operation}", service_name=SERVICE, operation_name=operation,
        slo_type=slo_type, target=target, **fields,
    )
    await storage.save_slo(slo)
    return slo


async def _seed() -> None:
    now = _now()
    await storage.save_service(Service(name=SERVICE, first_seen=now - timedelta(days=30), last_seen=now))
    await storage.save_operation(Operation(name=OPERATION, service_name=SERVICE, last_seen=now))


async def _insights(client) -> dict:
    registered_here = agent_registry.get("slo-agent") is None
    if registered_here:
        agent_registry.register(SloAgent())
    try:
        response = await client.get("/api/agents/slo-agent/insights")
    finally:
        if registered_here:
            agent_registry.unregister("slo-agent")
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def test_the_insights_rows_read_no_budget_as_no_data(client, memory_telemetry_store):
    await _seed()
    unmeasured = await _slo()

    data = await _insights(client)

    [op] = data["coverage"][0]["operations"]
    assert op["slos"]["latency"] == {
        "slo_id": unmeasured.id, "statement_short": "99% under 300 ms", "has_data": False,
        "budget_remaining": None, "burn_rate": None,
    }
    assert op["slos"]["availability"] is None
    [row] = data["budgets"]
    assert (row["budget_remaining"], row["has_data"]) == (None, False)
    assert (row["objective"], row["threshold_ms"], row["statement"], row["statement_short"]) == (
        0.99, 300.0, "99% of requests under 300 ms", "99% under 300 ms",
    )


async def test_the_insights_rows_read_a_measured_budget(client, memory_telemetry_store):
    await _seed()
    latency = await _slo(latency_objective=0.95)
    availability = await _slo(SloType.AVAILABILITY, 0.999)
    await storage.save_slo_budget(SloBudget(slo_id=latency.id, budget_remaining=0.62, burn_rate=0.38))
    await storage.save_slo_budget(SloBudget(slo_id=availability.id, budget_remaining=1.0, burn_rate=None, has_data=False))

    data = await _insights(client)

    [op] = data["coverage"][0]["operations"]
    assert op["slos"]["latency"]["budget_remaining"] == 0.62
    assert op["slos"]["latency"]["statement_short"] == "95% under 300 ms"
    assert (op["slos"]["availability"]["budget_remaining"], op["slos"]["availability"]["has_data"]) == (None, False)
    assert op["slos"]["availability"]["statement_short"] == "99.9%"
    assert {row["slo_id"]: row["budget_remaining"] for row in data["budgets"]} == {latency.id: 0.62, availability.id: None}


async def test_the_compliance_report_counts_no_data_neither_way(memory_telemetry_store):
    from agenttel_server.agents.memory import memory_for

    memory = await memory_for("slo-agent")
    report = await generate_compliance_report(memory, [
        {"slo_id": "a", "slo_name": "a", "service": "s", "operation": "o", "budget_remaining": 0.5, "burn_rate": 0.5},
        {"slo_id": "b", "slo_name": "b", "service": "s", "operation": "p", "budget_remaining": None, "burn_rate": None},
        {"slo_id": "c", "slo_name": "c", "service": "t", "operation": "q", "budget_remaining": None, "burn_rate": None},
    ])
    assert (report["total_slos"], report["slos_meeting_target"], report["compliance_pct"]) == (1, 1, 100.0)
    assert [risk["slo_id"] for risk in report["top_risks"]] == ["a"]
    by_service = {entry["service"]: entry for entry in report["service_breakdown"]}
    assert by_service["s"]["avg_budget_remaining"] == 0.5
    assert (by_service["t"]["avg_budget_remaining"], by_service["t"]["compliance_pct"]) == (None, None)


def _pair(tight_burn: float | None, fast_burn: float) -> tuple[list[SloDefinition], dict[str, SloBudget]]:
    tight = SloDefinition(id="tight", name="t", service_name=SERVICE, slo_type=SloType.AVAILABILITY, target=0.999, window_days=7)
    fast = SloDefinition(id="fast", name="f", service_name=SERVICE, operation_name=OPERATION, slo_type=SloType.LATENCY, target=300.0)
    return [tight, fast], {
        "tight": SloBudget(slo_id="tight", budget_remaining=0.4, burn_rate=tight_burn),
        "fast": SloBudget(slo_id="fast", budget_remaining=0.9, burn_rate=fast_burn),
    }


async def test_the_forecasts_pair_the_tightest_slos_budget_with_its_own_burn_and_window(memory_telemetry_store):
    """40% left, burn 1.5 over a 7-day window: 44.8 h. The latency SLO's noisy 8.3 and 30 days aren't its."""
    agent = ErrorBudgetAgent()
    slos, budgets = _pair(1.5, 8.3)
    sb = summarize(slos, budgets)[SERVICE]
    assert (sb.tightest_burn_rate, sb.window_days, sb.objective) == (1.5, 7, 0.999)
    summary = {
        "service": SERVICE, "slo_count": 2, "avg_budget_remaining": 0.65, "min_budget_remaining": sb.min_budget_remaining,
        "avg_burn_rate": 4.9, "max_burn_rate": sb.max_burn_rate,
        "tightest_burn_rate": sb.tightest_burn_rate, "tightest_window_days": sb.window_days,
        "zone": "yellow", "slos": [],
    }

    analysis = agent._heuristic_analysis([summary], [])
    assessment = analysis["service_assessments"][0]

    # The mixed pair would be 0.4 x 720 / 8.3 = 34.7 h, and read 1.4 d in the sentence.
    assert "CRITICAL" in assessment["deployment_recommendation"]
    assert "44" in assessment["deployment_recommendation"] or "1.9 days" in assessment["deployment_recommendation"]


async def test_a_tightest_slo_settling_under_1x_isnt_critical_whatever_the_other_burns(memory_telemetry_store):
    agent = ErrorBudgetAgent()
    slos, budgets = _pair(0.5, 8.3)
    sb = summarize(slos, budgets)[SERVICE]
    summary = {
        "service": SERVICE, "slo_count": 2, "avg_budget_remaining": 0.65, "min_budget_remaining": sb.min_budget_remaining,
        "avg_burn_rate": 4.4, "max_burn_rate": sb.max_burn_rate,
        "tightest_burn_rate": sb.tightest_burn_rate, "tightest_window_days": sb.window_days,
        "zone": "yellow", "slos": [],
    }
    assessment = agent._heuristic_analysis([summary], [])["service_assessments"][0]
    assert "CRITICAL" not in assessment["deployment_recommendation"]


async def test_a_quiet_latency_slo_no_longer_blocks_a_zone_for_being_quiet():
    budget = SloBudget(slo_id="s", budget_remaining=0.3, burn_rate=None, p99_ms=None)
    assert budget.drives_zones is True
    assert SloBudget(slo_id="s", budget_remaining=0.3, burn_rate=None, low_traffic=True).drives_zones is False
    assert SloBudget(slo_id="s", budget_remaining=0.3, burn_rate=None, warming_up=True).drives_zones is False


async def test_an_objective_edit_is_audited_and_reaches_the_reports_note(client, memory_telemetry_store):
    await _seed()
    slo = await _slo()
    to = floor_to(_now(), MINUTE) + MINUTE
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=100, latency_ms=100.0, at=to - 2 * HOUR)

    response = await client.patch(f"/api/slos/{slo.id}", json={"target": 300.0, "objective": 0.95, "reason": "too tight for now"})
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert (data["previous_target"], data["previous_objective"]) == (300.0, 0.99)
    assert "impact_forecast" not in data

    page = await storage.query_audit_entries(AuditQuery(action_types=("slo_target_edited",)), limit=5)
    [entry] = [e for e in page.entries if e.input_data.get("slo_id") == slo.id]
    assert (entry.input_data["previous_objective"], entry.input_data["new_objective"]) == (0.99, 0.95)
    assert "99% of requests under 300 ms" in entry.description and "95% of requests under 300 ms" in entry.description

    report = (await client.get("/api/report", params={
        "from": (to - timedelta(days=1)).isoformat(), "to": to.isoformat(),
    })).json()["data"]
    [row] = [r for r in report["slos"] if r["slo_id"] == slo.id]
    assert row["note"]["code"] == "target_changed"
    assert (row["note"]["previous_target"], row["note"]["previous_objective"]) == (300.0, 0.99)


async def test_a_target_only_edit_keeps_the_old_note_and_says_nothing_of_objectives(client, memory_telemetry_store):
    await _seed()
    slo = await _slo()
    response = await client.patch(f"/api/slos/{slo.id}", json={"target": 400.0, "reason": "a looser threshold"})
    assert response.status_code == 200, response.text
    page = await storage.query_audit_entries(AuditQuery(action_types=("slo_target_edited",)), limit=5)
    [entry] = [e for e in page.entries if e.input_data.get("slo_id") == slo.id]
    assert "previous_objective" not in entry.input_data
    assert "target changed from 300.0 to 400.0" in entry.description


@pytest.mark.parametrize("fields", [{"objective": 0.8}, {"objective": 0.9995}, {"objective": 2.0}])
async def test_patch_refuses_an_objective_out_of_range(client, memory_telemetry_store, fields):
    slo = await _slo()
    response = await client.patch(f"/api/slos/{slo.id}", json={"target": 300.0, "reason": "try this one", **fields})
    assert response.status_code == 422
    assert (await storage.get_slo(slo.id)).latency_objective == 0.99


async def test_an_availability_slo_has_no_objective_to_patch_or_post(client, memory_telemetry_store):
    slo = await _slo(SloType.AVAILABILITY, 0.999)
    response = await client.patch(f"/api/slos/{slo.id}", json={"target": 0.999, "objective": 0.99, "reason": "try this one"})
    assert response.status_code == 422
    created = await client.post("/api/slos", json={
        "name": "n", "service_name": SERVICE, "slo_type": "availability", "target": 0.999, "objective": 0.99,
    })
    assert created.status_code == 422


async def test_the_list_serves_the_budget_counts(client, memory_telemetry_store):
    slo = await _slo()
    await storage.save_slo_budget(SloBudget(
        slo_id=slo.id, budget_remaining=0.0, burn_rate=2.0, sli=0.98, bad=20.0, total=1000.0, allowed_bad=10.0,
        low_traffic=True, status="at_risk", status_reason="low_traffic",
    ))
    rows = (await client.get("/api/slos")).json()["data"]
    [row] = [r for r in rows if r["id"] == slo.id]
    assert (row["budget_bad"], row["budget_total"], row["budget_allowed_bad"], row["budget_low_traffic"]) == (20.0, 1000.0, 10.0, True)
    assert (row["budget_status"], row["budget_status_reason"]) == ("at_risk", "low_traffic")
    saved = await storage.get_slo_budget(slo.id)
    assert (saved.bad, saved.total, saved.allowed_bad) == (20.0, 1000.0, 10.0)


async def test_the_deploy_check_reads_only_budgets_that_can_set_a_zone(memory_telemetry_store):
    await _seed()
    quiet = await _slo()
    await storage.save_slo_budget(SloBudget(slo_id=quiet.id, budget_remaining=0.0, burn_rate=None, low_traffic=True))
    agent = ErrorBudgetAgent()
    message = AgentMessage(from_agent="ci", to_agent=agent.id, query="can_deploy", params={"service": SERVICE})

    answer = await agent._handle_can_deploy(message)

    assert answer["can_deploy"] is True  # two slow requests of 150 aren't a reason to stop deploys
    assert answer["zone"] == "green"


async def test_the_insights_proposals_carry_the_share(client, memory_telemetry_store):
    await _seed()
    await storage.save_slo_proposal(SloProposal(
        id=str(uuid.uuid4()), agent_id="slo-agent", service_name=SERVICE, operation_name=OPERATION, slo_type=SloType.LATENCY,
        proposed_target=8.0, reasoning="r", observed_baseline=6.2, headroom_pct=29.0,
        observed_share=0.993, observed_share_from=_now() - timedelta(days=14), observed_share_days=14,
    ))
    [row] = (await _insights(client))["proposals"]
    assert (row["observed_share"], row["observed_share_days"]) == (0.993, 14)
    assert row["statement_short"] == "99% under 8 ms"
    assert isinstance(row["observed_share_from"], str)
