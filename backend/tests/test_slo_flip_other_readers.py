"""The other readers of an SLO's budget, once latency is a real budget.

    insights rows ──▶ no data is null, never a full budget
    compliance report ──▶ no data counts neither way
    Error Budget forecasts ──▶ the tightest SLO's budget, burn and window, not the fastest SLO's
    audit and Report note ──▶ the objective an edit started from
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agenttel_server.agents.coordinator import AgentMessage, coordinator
from agenttel_server.agents.error_budget import ErrorBudgetAgent
from agenttel_server.agents.error_budget.attribution import (
    attribute_burn_to_operations,
    correlate_burn_with_deploys,
)
from agenttel_server.agents.error_budget.forecasting import (
    forecast_exhaustion,
    forecast_exhaustion_with_confidence,
)
from agenttel_server.agents.error_budget.service_budgets import active_freezes, summarize
from agenttel_server.agents.error_budget.tools import (
    DeploySafetyInput,
    _tool_check_deploy_safety,
)
from agenttel_server.agents.registry import agent_registry
from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.agents.slo.reports import generate_compliance_report
from agenttel_server.agents.slo.tools import ForecastBreachInput, _tool_forecast_slo_breach
from agenttel_server.data.storage import storage
from agenttel_server.models.approval import ApprovalRequest
from agenttel_server.models.audit import AuditQuery
from agenttel_server.models.capabilities import ToolCallContext
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import SloBudget, SloDefinition, SloProposal, SloType
from agenttel_server.platform.audit_labels import action_label_for
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.slo.measure import measure_slos
from agenttel_server.platform.slo.status import slice_status
from agenttel_server.platform.slo.windows import Counts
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
        "forecast_slo_name": sb.forecast_slo_name, "forecast_remaining": sb.forecast_remaining,
        "forecast_burn_rate": sb.forecast_burn_rate, "forecast_window_days": sb.forecast_window_days,
        "forecast_firing": sb.forecast_firing,
        "zone": "yellow", "slos": [],
    }

    analysis = agent._heuristic_analysis([summary], [])
    assessment = analysis["service_assessments"][0]

    # No burn row firing anywhere: neither the 1.5 nor the 8.3 is a projection.
    assert "CRITICAL" not in assessment["deployment_recommendation"]
    assert "Burning at 1.5×, but no alert is firing, so no run-out is forecast" in assessment["reasoning"] or "no alert is firing" in assessment["reasoning"]


async def test_the_forecast_reports_the_soonest_across_slos_and_names_it():
    """Availability 40% left, not burning; latency 98% left and a row firing at 100x."""
    tight = SloDefinition(id="tight", name="checkout availability", service_name=SERVICE, slo_type=SloType.AVAILABILITY, target=0.999)
    fast = SloDefinition(id="fast", name="checkout latency", service_name=SERVICE, operation_name=OPERATION, slo_type=SloType.LATENCY, target=300.0)
    budgets = {
        "tight": SloBudget(slo_id="tight", budget_remaining=0.4, burn_rate=0.0),
        "fast": SloBudget(slo_id="fast", budget_remaining=0.98, burn_rate=100.0, exhaustion_hours=7.1, firing_alert={"severity": "critical", "long_burn_rate": 100.0}),
    }
    sb = summarize([tight, fast], budgets)[SERVICE]
    assert sb.tightest_slo_id == "tight"  # it still sets the zone
    assert (sb.forecast_slo_id, sb.forecast_burn_rate, sb.forecast_firing, sb.forecast_hours) == ("fast", 100.0, True, 7.1)

    forecast = forecast_exhaustion_with_confidence(
        sb.forecast_remaining, sb.forecast_burn_rate, sb.forecast_window_days, sustained=sb.forecast_firing,
        slo_name=sb.forecast_slo_name, runs_out=lambda _: sb.forecast_hours,
    )
    assert forecast["hours_to_exhaustion"] == 7.1
    assert forecast["summary"].startswith("checkout latency: Runs out in")
    assert forecast["is_critical"] is True


@pytest.mark.parametrize("burn", [None, 0.0, 0.5, 1.0, 3.0])
def test_a_spent_budget_reads_the_same_at_any_burn(burn):
    forecast = forecast_exhaustion(0.0, burn, 30, sustained=False)
    assert (forecast["hours_until_exhaustion"], forecast["is_critical"], forecast["summary"]) == (
        0.0, True, "Budget is already spent",
    )


def test_an_hour_just_over_1_on_a_nearly_empty_budget_isnt_critical():
    """The false "Budget exhausts in 1.9 days": 6.4% left, last hour at 1.03, no row firing."""
    forecast = forecast_exhaustion(0.0644, 1.0337, 30, sustained=False)
    assert forecast["is_critical"] is False and forecast["exhaustion_date"] is None
    assert forecast["summary"] == "Burning at 1.03×, but no alert is firing, so no run-out is forecast"
    assert forecast_exhaustion(0.5, 0.9, 30, sustained=False)["summary"] == "At this rate the budget doesn't run out"
    # With a row firing it projects, from what rolls off too: far off, so not critical either.
    firing = forecast_exhaustion(0.0644, 1.0337, 30)
    assert firing["is_critical"] is False and firing["hours_until_exhaustion"] == pytest.approx(472.7, abs=20)


def test_a_90_percent_objective_can_read_breached():
    """A full outage burns at 10x at 90%: it has to be able to get past the cut-off."""
    assert slice_status(Counts(1000.0, 999.0), 0.90) == "breached"
    assert slice_status(Counts(1000.0, 400.0), 0.90) == "at_risk"
    assert slice_status(Counts(1000.0, 999.0), 0.93) == "breached"
    # At 95% and up the cut-off is the 10x it always was.
    assert slice_status(Counts(1000.0, 500.0), 0.95) == "at_risk"
    assert slice_status(Counts(1000.0, 501.0), 0.95) == "breached"
    assert slice_status(Counts(10_000.0, 101.0), 0.999) == "breached"


def test_a_slice_of_too_few_requests_cant_read_breached():
    assert slice_status(Counts(2.0, 2.0), 0.99) == "at_risk"  # burn 100, as the status now reads it
    assert slice_status(Counts(5.0, 5.0), 0.99) == "breached"


async def test_a_tightest_slo_settling_under_1x_isnt_critical_whatever_the_other_burns(memory_telemetry_store):
    agent = ErrorBudgetAgent()
    slos, budgets = _pair(0.5, 8.3)
    sb = summarize(slos, budgets)[SERVICE]
    summary = {
        "service": SERVICE, "slo_count": 2, "avg_budget_remaining": 0.65, "min_budget_remaining": sb.min_budget_remaining,
        "avg_burn_rate": 4.4, "max_burn_rate": sb.max_burn_rate, "forecast_firing": False,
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
    assert "changed from 99% of requests under 300 ms to 99% of requests under 400 ms" in entry.description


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
    # And never a made-up "healthy at 100%": there's no budget to go on, so it says that.
    assert answer["zone"] is None and answer["budget_remaining"] is None
    assert "No budget can set a zone" in answer["reason"]


async def test_budget_status_and_report_show_a_thin_budget_without_a_zone(memory_telemetry_store):
    await _seed()
    quiet = await _slo()
    await storage.save_slo_budget(SloBudget(slo_id=quiet.id, budget_remaining=0.0, burn_rate=None, low_traffic=True))
    agent = ErrorBudgetAgent()

    status = await agent._handle_budget_status(AgentMessage(
        from_agent="ci", to_agent=agent.id, query="budget_status", params={"service": SERVICE},
    ))
    assert status["overall_zone"] is None
    [row] = status["budgets"]
    assert (row["zone"], row["budget_remaining"], row["low_traffic"]) == (None, 0.0, True)

    report = await agent._handle_budget_report()
    [service] = [s for s in report["services"] if s["service"] == SERVICE]
    assert (service["zone"], service["min_budget_remaining"]) == (None, None)
    single = await agent._handle_budget_status(AgentMessage(
        from_agent="ci", to_agent=agent.id, query="budget_status", params={"slo_id": quiet.id},
    ))
    assert single["zone"] is None


async def _freeze_request(service: str = SERVICE) -> str:
    approval = ApprovalRequest(
        id=str(uuid.uuid4()), agent_id="error-budget-agent", action_id=str(uuid.uuid4()), action_type="enforce_deployment_freeze",
        description="d", reasoning="r", params={"service": service, "budget_remaining": 0.05, "burn_rate": 5.0}, risk_level="high",
    )
    await storage.save_approval(approval)
    return approval.id


async def test_a_freeze_request_closes_when_the_zone_stops_being_red(memory_telemetry_store):
    agent = ErrorBudgetAgent()
    request = await _freeze_request()
    other = await _freeze_request("still-red")

    for action in await agent.decide({
        "service_assessments": [],
        "service_zones": {SERVICE: {"zone": "yellow", "budget_remaining": 0.4}, "still-red": {"zone": "red", "budget_remaining": 0.05}},
    }):
        await agent.act(action)

    closed = await storage.get_approval(request)
    assert (closed.status.value, closed.closed_reason) == ("expired", "budget recovered")
    assert (await storage.get_approval(other)).status.value == "pending"


async def test_a_freeze_request_closes_when_its_slo_is_edited(client, memory_telemetry_store):
    await _seed()
    slo = await _slo()
    request = await _freeze_request()

    assert (await client.patch(f"/api/slos/{slo.id}", json={"target": 500.0, "reason": "too tight for now"})).status_code == 200

    closed = await storage.get_approval(request)
    assert (closed.status.value, closed.closed_reason) == ("expired", "SLO changed")


async def _deploy_tool(service: str = SERVICE):
    return await _tool_check_deploy_safety(
        DeploySafetyInput(service=service), ToolCallContext(tenant_id="ignored", caller_agent_id="error-budget-agent"),
    )


@pytest.fixture
def eb_agent_answers(monkeypatch):
    agent = ErrorBudgetAgent()

    async def ask(message: AgentMessage) -> SimpleNamespace:
        return SimpleNamespace(data=await agent.handle_message(message), success=True, status="ok", error=None)

    monkeypatch.setattr(coordinator, "send", ask)


async def test_the_deploy_tool_with_no_zone_says_so_and_no_percentage(memory_telemetry_store, eb_agent_answers):
    await _seed()
    quiet = await _slo()
    await storage.save_slo_budget(SloBudget(slo_id=quiet.id, budget_remaining=0.0, burn_rate=None, low_traffic=True))

    output = await _deploy_tool()

    assert (output.budget_remaining, output.zone, output.can_deploy) == (None, None, True)
    synthesis = output.to_synthesis()
    assert "%" not in " ".join(synthesis.evidence) and "No budget can set a zone" in " ".join(synthesis.evidence)


async def test_the_deploy_tool_on_a_service_wide_slo_says_it_needs_an_operation(memory_telemetry_store, eb_agent_answers):
    await _seed()
    slo = SloDefinition(id=str(uuid.uuid4()), name="whole", service_name=SERVICE, slo_type=SloType.LATENCY, target=300.0)
    await storage.save_slo(slo)
    output = await _deploy_tool()
    assert output.reason == "This SLO covers a whole service, so it sets no budget. Create one on an operation."
    assert "%" not in " ".join(output.to_synthesis().evidence)


async def test_the_deploy_tool_on_no_slo_and_on_a_freeze_prints_no_made_up_budget(memory_telemetry_store, eb_agent_answers):
    await _seed()
    assert (await _deploy_tool()).budget_remaining is None
    assert "%" not in " ".join((await _deploy_tool()).to_synthesis().evidence)
    await storage.start_deploy_freeze(SERVICE, "r", "p")
    frozen = await _deploy_tool()
    assert (frozen.can_deploy, frozen.budget_remaining) == (False, None)
    assert "%" not in " ".join(frozen.to_synthesis().evidence)


async def test_a_real_regression_warns_on_a_service_the_llm_wasnt_shown(memory_telemetry_store):
    """An LLM's assessments leave out green services; the budgets' own zones don't."""
    agent = ErrorBudgetAgent()
    actions = await agent.decide({
        "service_assessments": [{"service": "other", "zone": "red", "min_budget_remaining": 0.05}],
        "service_zones": {SERVICE: {"zone": "green", "budget_remaining": 0.8}, "other": {"zone": "red", "budget_remaining": 0.05}},
        "deploy_correlations": [{
            "is_likely_cause": True, "deploy_service": SERVICE, "deploy_version": "2",
            "deployed_at": "2026-11-01T10:00:00+00:00", "burn_rate_before": 0.1, "burn_rate_after": 3.0, "burn_rate_change": 2.9,
            "correlation_confidence": 1.0,
        }],
    })
    [warning] = [a for a in actions if "deploy_correlation" in a.params]
    assert (warning.params["zone"], warning.params["budget_remaining"]) == ("green", 0.8)


async def test_a_freeze_on_a_service_with_no_budget_doesnt_lift_by_itself(memory_telemetry_store):
    await _seed()
    await storage.save_slo(SloDefinition(id=str(uuid.uuid4()), name="whole", service_name=SERVICE, slo_type=SloType.LATENCY, target=300.0))
    await storage.start_deploy_freeze(SERVICE, "r", "p")
    [freeze] = await active_freezes()
    assert freeze["lifts_by_itself"] is False


async def test_the_reports_row_says_a_service_wide_slo_needs_an_operation(client, memory_telemetry_store):
    await _seed()
    slo = SloDefinition(id=str(uuid.uuid4()), name="whole", service_name=SERVICE, slo_type=SloType.LATENCY, target=300.0)
    await storage.save_slo(slo)
    to = floor_to(_now(), MINUTE) + MINUTE
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=100, latency_ms=100.0, at=to - 2 * HOUR)
    report = (await client.get("/api/report", params={"from": (to - timedelta(days=1)).isoformat(), "to": to.isoformat()})).json()["data"]
    [row] = [r for r in report["slos"] if r["slo_id"] == slo.id]
    assert (row["unmeasurable_reason"], row["note"]["code"], row["p99_ms"], row["result"]) == ("needs_operation", "needs_operation", None, "no_data")
    series = (await client.get(f"/api/slos/{slo.id}/series", params={"from": (to - timedelta(days=1)).isoformat(), "to": to.isoformat()})).json()["data"]
    assert series["buckets"]
    assert {bucket["p99_ms"] for bucket in series["buckets"]} == {None}


async def test_the_budget_tools_print_no_percentage_on_a_service_wide_slo(memory_telemetry_store):
    from agenttel_server.agents.error_budget.tools import ErrorBudgetEntry, ErrorBudgetStatusOutput

    output = ErrorBudgetStatusOutput(service=SERVICE, overall_zone=None, budgets=[ErrorBudgetEntry(
        slo_name="whole", budget_remaining=None, has_data=False, unmeasurable_reason="needs_operation", zone=None,
    )]).to_synthesis()
    text = " ".join(output.evidence)
    assert "needs an operation" in text and "None" not in text and "%" not in text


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


async def test_a_saved_service_wide_latency_slo_reads_as_not_measurable(client, memory_telemetry_store):
    """Rollups sum every span kind, so its share is of spans, not requests, wrong in both directions."""
    await _seed()
    slo = SloDefinition(id=str(uuid.uuid4()), name="whole", service_name=SERVICE, slo_type=SloType.LATENCY, target=300.0)
    await storage.save_slo(slo)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=200, latency_ms=900.0, at=_now() - timedelta(minutes=5))

    status = (await measure_slos(get_tenant_id(), [slo]))[slo.id]

    budget = status.budget
    assert (budget.has_data, budget.drives_zones, budget.status, budget.status_reason) == (False, False, "no_data", "needs_operation")
    assert status.alerts == [] and budget.bad is None
    await storage.save_slo_budget(budget)
    [row] = [r for r in (await client.get("/api/slos")).json()["data"] if r["id"] == slo.id]
    assert (row["unmeasurable_reason"], row["budget_status_reason"], row["budget_remaining"]) == ("needs_operation", "needs_operation", None)
    assert (await client.get(f"/api/slos/{slo.id}/budget")).json()["data"]["slo"]["unmeasurable_reason"] == "needs_operation"


async def test_the_breach_tool_uses_the_budgets_own_figure_on_its_own_window(memory_telemetry_store, monkeypatch):
    """A 7-day SLO at 50x on half its budget: 1.7 h, where 720 h would say 7.2 h."""
    await _seed()
    slo = await _slo(window_days=7)
    await storage.save_slo_budget(SloBudget(
        slo_id=slo.id, budget_remaining=0.5, burn_rate=50.0, exhaustion_hours=1.7,
        firing_alert={"severity": "critical", "long_burn_rate": 50.0},
    ))
    agent = SloAgent()
    answer = await agent.handle_message(AgentMessage(from_agent="t", to_agent=agent.id, query="budget_status", params={"service": SERVICE}))
    [row] = answer["budgets"]
    assert (row["window_days"], row["exhaustion_hours"]) == (7, 1.7)

    async def ask(message: AgentMessage) -> SimpleNamespace:
        return SimpleNamespace(data=answer, success=True, status="ok", error=None)

    monkeypatch.setattr(coordinator, "send", ask)
    output = await _tool_forecast_slo_breach(ForecastBreachInput(service=SERVICE), ToolCallContext(tenant_id="ignored", caller_agent_id="slo-agent"))
    [forecast] = output.forecasts
    assert (forecast.hours_to_breach, forecast.risk_level) == (1.7, "critical")


@pytest.mark.parametrize("hours, risk", [(47.9, "critical"), (48.0, "warning"), (490.0, "warning")])
async def test_the_breach_tool_calls_it_critical_under_two_days_as_the_forecast_does(hours, risk, monkeypatch):
    from agenttel_server.agents.coordinator import coordinator
    from agenttel_server.agents.slo.tools import ForecastBreachInput, _tool_forecast_slo_breach

    async def ask(message):
        return SimpleNamespace(data={"budgets": [{"slo_name": "b", "budget_remaining": 0.5, "burn_rate": 2.0, "exhaustion_hours": hours}]})

    monkeypatch.setattr(coordinator, "send", ask)
    [forecast] = (await _tool_forecast_slo_breach(ForecastBreachInput(service=SERVICE), ToolCallContext(tenant_id="t", caller_agent_id="c"))).forecasts
    assert (forecast.hours_to_breach, forecast.risk_level) == (hours, risk)


@pytest.mark.parametrize("held", [1.0, None])
async def test_the_breach_tool_says_no_data_rather_than_safe_at_100(held, monkeypatch):
    from agenttel_server.agents.coordinator import coordinator
    from agenttel_server.agents.slo.tools import ForecastBreachInput, _tool_forecast_slo_breach

    async def ask(message):
        return SimpleNamespace(data={"budgets": [{"slo_name": "b", "budget_remaining": held, "burn_rate": None, "has_data": False}]})

    monkeypatch.setattr(coordinator, "send", ask)
    [forecast] = (await _tool_forecast_slo_breach(ForecastBreachInput(service=SERVICE), ToolCallContext(tenant_id="t", caller_agent_id="c"))).forecasts
    assert (forecast.budget_remaining_pct, forecast.hours_to_breach, forecast.risk_level) == (None, None, "no_data")


def test_a_row_is_what_makes_a_burn_critical():
    from agenttel_server.agents.slo.tools import SLOBudgetItem, SLOBudgetStatusOutput

    quiet = SLOBudgetStatusOutput(service="s", budgets=[SLOBudgetItem(slo_name="q", burn_rate=11.1, budget_remaining=0.99)]).to_synthesis()
    assert (quiet.severity, quiet.root_cause) == ("medium", None)  # one slow request in nine
    firing = SLOBudgetStatusOutput(service="s", budgets=[SLOBudgetItem(
        slo_name="q", burn_rate=11.1, budget_remaining=0.5, firing_alert={"severity": "critical"},
    )]).to_synthesis()
    assert firing.severity == "critical" and firing.root_cause


def test_a_row_waiting_on_a_person_reads_asked():
    assert action_label_for("enforce_deployment_freeze", "pending") == "Asked to record a freeze"
    assert action_label_for("enforce_deployment_freeze", "executed") == "Recorded a freeze"


async def test_the_compliance_report_doesnt_count_warming_up_as_failing_or_a_risk(memory_telemetry_store):
    from agenttel_server.agents.memory import memory_for

    report = await generate_compliance_report(await memory_for("slo-agent"), [
        {"slo_id": "w", "service": "s", "budget_remaining": 0.0, "burn_rate": 5.0, "warming_up": True},
        {"slo_id": "m", "service": "s", "budget_remaining": 0.5, "burn_rate": 0.5},
    ])
    assert (report["total_slos"], report["compliance_pct"]) == (1, 100.0)
    assert [risk["slo_id"] for risk in report["top_risks"]] == ["m"]


# --- A deploy as the likely cause -------------------------------------------------------------------


def _deploy_history(deployed: datetime, before: list[tuple[float, float]], after: list[tuple[float, float]]) -> list[dict]:
    """Five-minute points, (burn, bad), either side of a deploy."""
    points = [
        {"timestamp": (deployed - (len(before) - i) * timedelta(minutes=5)).isoformat(), "burn_rate": burn, "bad": bad}
        for i, (burn, bad) in enumerate(before)
    ]
    return points + [
        {"timestamp": (deployed + (i + 1) * timedelta(minutes=5)).isoformat(), "burn_rate": burn, "bad": bad}
        for i, (burn, bad) in enumerate(after)
    ]


@pytest.mark.parametrize(("before", "after", "likely"), [
    ([(0.0, 0.0)] * 6, [(0.08, 1.0)] + [(0.0, 0.0)] * 5, False),  # one slow request, from a burn of 0
    ([(0.1, 1.0)] * 6, [(0.3, 3.0)] * 6, False),  # triples, and stays well under sustainable
    ([(0.0, 0.0)] * 6, [(3.0, 0.5)] * 6, False),  # over 1, on 3 bad requests in all
    ([(0.0, 0.0)] * 6, [(3.0, 2.0)] * 6, True),  # from nothing to a real burn
    ([(1.0, 10.0)] * 6, [(1.2, 12.0)] * 6, False),  # over 1, but it was already
    ([(1.0, 10.0)] * 6, [(4.0, 40.0)] * 6, True),
])
def test_a_deploy_is_the_likely_cause_only_on_a_real_signal(before, after, likely):
    deployed = _now() - timedelta(hours=2)
    [result] = correlate_burn_with_deploys(
        _deploy_history(deployed, before, after), [{"service": SERVICE, "version": "2", "timestamp": deployed.isoformat()}],
    )
    assert result["is_likely_cause"] is likely


async def test_a_deploy_warns_once_with_the_services_real_zone(memory_telemetry_store):
    agent = ErrorBudgetAgent()
    analysis = {
        "service_assessments": [{"service": SERVICE, "zone": "yellow", "min_budget_remaining": 0.4}],
        "deploy_correlations": [{
            "is_likely_cause": True, "deploy_service": SERVICE, "deploy_version": "2",
            "deployed_at": "2026-11-01T10:00:00+00:00", "burn_rate_before": 0.1, "burn_rate_after": 3.0, "burn_rate_change": 2.9,
            "correlation_confidence": 1.0,
        }],
    }

    def warnings(actions) -> list:
        return [a for a in actions if a.action_type == "budget_warning" and "deploy_correlation" in a.params]

    [warning] = warnings(await agent.decide(analysis))
    assert (warning.params["zone"], warning.params["budget_remaining"]) == ("yellow", 0.4)
    assert warnings(await agent.decide(analysis)) == []


async def test_a_reallocation_is_recommended_once_per_episode(memory_telemetry_store):
    agent = ErrorBudgetAgent()

    def analysis(zone: str) -> dict:
        return {
            "service_assessments": [
                {"service": "needy", "zone": zone, "min_budget_remaining": 0.05},
                # Budget moves only from a service the budgets know.
                {"service": "rich", "zone": "green", "min_budget_remaining": 0.9},
            ],
            "reallocation_recommendations": [{"from_service": "rich", "to_service": "needy", "reasoning": "r"}],
        }

    def recommended(actions) -> int:
        return sum(a.action_type == "recommend_budget_reallocation" for a in actions)

    assert recommended(await agent.decide(analysis("red"))) == 1
    assert recommended(await agent.decide(analysis("red"))) == 0
    await agent.decide({"service_assessments": [{"service": "needy", "zone": "green", "min_budget_remaining": 0.9}]})
    assert recommended(await agent.decide(analysis("red"))) == 1


def test_a_latency_budgets_burn_is_on_its_own_operation():
    [result] = attribute_burn_to_operations(
        [{"slo_id": "s", "slo_name": "n", "service": SERVICE, "slo_type": "latency", "operation": "POST /pay"}],
        [{"service": SERVICE, "operation": "GET /health", "error_rate": 0.01, "throughput_rpm": 100.0},
         {"service": SERVICE, "operation": "POST /pay", "error_rate": 0.0, "throughput_rpm": 10.0}],
    )
    assert (result["top_burner"], result["burn_contribution_pct"]) == ("POST /pay", 100.0)
    [whole] = attribute_burn_to_operations(
        [{"slo_id": "s", "slo_name": "n", "service": SERVICE, "slo_type": "latency", "operation": None}],
        [{"service": SERVICE, "operation": "GET /health", "error_rate": 0.01, "throughput_rpm": 100.0}],
    )
    assert whole["top_burner"] == "unknown"


async def test_what_if_projects_on_the_slos_own_window(client, memory_telemetry_store):
    await _seed()
    slo = await _slo(SloType.AVAILABILITY, 0.999, window_days=7)
    await storage.save_slo_budget(SloBudget(slo_id=slo.id, budget_remaining=0.5, burn_rate=2.0))
    now = datetime.now(timezone.utc)
    for hours_ago in range(1, 7 * 24):
        await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=2000, errors=1, at=now - timedelta(hours=hours_ago))

    answer = (await client.post("/api/error-budget/what-if", json={"service": SERVICE, "assumed_error_rate": 0.002})).json()["data"]

    # Burn 2 on half a 7-day budget, spread evenly: 56 h, not the 240 h of a 30-day one.
    assert answer["projected_exhaustion_hours"] == pytest.approx(56.0, abs=1.5)


def test_waiting_rows_read_as_asked_for_every_action_that_waits():
    assert action_label_for("adjust_slo_target", "pending") == "Asked to change an SLO target"
    assert action_label_for("adjust_slo_target", "executed") == "Changed an SLO target"
    assert action_label_for("create_slo", "pending") == "Asked to create an SLO"
