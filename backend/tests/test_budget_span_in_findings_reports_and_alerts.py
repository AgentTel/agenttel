"""The budget left in the agents' findings, the compliance report and the SLO agent's remembered alerts gives its
span when that is shorter than its SLO's window, as the agents' reasons and tools do:

    the Error Budget agent's finding ──▶ "Error budget at 18% (measured over 1.1 of 30 days) for checkout"
    its data, the report's top risks
    and the SLO agent's active alerts ──▶ measured_over: "1.1 of 30 days"

Over the whole window, or over no data, there is none: no words and no field. Ask Agent's context leaves the field
out over no data too, as the tools do.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents.memory import memory_for
from agenttel_server.agents.slo.reports import generate_compliance_report
from agenttel_server.api.chat import _gather_context
from agenttel_server.data.storage import storage
from agenttel_server.models.slo import SloBudget, SloDefinition, SloType
from tests.sli_traffic import OPERATION, SERVICE

DAY_AND_A_BIT = timedelta(hours=26.4)  # "1.1 of 30 days"
# How much history a budget has, the span in data, and what follows its figure in a sentence: None is the whole window
SPANS = [
    pytest.param(DAY_AND_A_BIT, "1.1 of 30 days", " (measured over 1.1 of 30 days)", id="1.1 of 30 days"),
    pytest.param(timedelta(hours=18.2), "18 hours of 30 days", " (measured over 18 hours of 30 days)", id="18 hours of 30 days"),
    pytest.param(None, None, "", id="the whole window"),
]


async def _slo() -> SloDefinition:
    slo = SloDefinition(
        id=str(uuid.uuid4()), name=f"{SERVICE}-availability", service_name=SERVICE,
        operation_name=OPERATION, slo_type=SloType.AVAILABILITY, target=0.999,
    )
    await storage.save_slo(slo)
    return slo


async def _measured(slo: SloDefinition, left: float, burn: float | None, history: timedelta | None, **budget: object) -> None:
    """``slo``'s budget, measured just now over ``history`` (None: the whole window)."""
    now = datetime.now(timezone.utc)
    await storage.save_slo_budget(SloBudget(
        slo_id=slo.id, budget_remaining=left, burn_rate=burn, bad=(1 - left) * 100, total=100_000.0, allowed_bad=100.0,
        computed_at=now, covered_from=now - history if history is not None else None,
        **budget,  # type: ignore[arg-type]
    ))


def _field(span: str | None) -> dict[str, str]:
    return {"measured_over": span} if span else {}


# --- the Error Budget agent's finding in GET /api/agents/insights ----------------------------------------


@pytest.mark.parametrize(("history", "span", "measured"), SPANS)
async def test_the_error_budget_agents_finding_gives_the_span_of_its_budget_left(
    history, span, measured, client, all_agents, memory_telemetry_store,
):
    await _measured(await _slo(), 0.177, 2.0, history)

    insights = (await client.get("/api/agents/insights", params={"service": SERVICE})).json()["data"]

    [finding] = [i for i in insights if i["agent"] == "error-budget-agent"]
    assert finding["summary"] == f"Error budget at 18%{measured} for {SERVICE}"
    assert {key: finding["data"][key] for key in finding["data"] if key == "measured_over"} == _field(span)


# --- the SLO agent's compliance report ----------------------------------------------------------------------


@pytest.mark.parametrize(("span", "field"), [("1.1 of 30 days", {"measured_over": "1.1 of 30 days"}), (None, {})], ids=[
    "1.1 of 30 days", "the whole window",
])
async def test_the_compliance_reports_risks_give_the_span_beside_their_budget_left(span, field, memory_telemetry_store):
    report = await generate_compliance_report(await memory_for("slo-agent"), [
        {"slo_id": "m", "service": SERVICE, "budget_remaining": 0.042, "burn_rate": 2.0, **({"budget_span": span} if span else {})},
    ])

    [risk] = report["top_risks"]
    assert risk["budget_remaining"] == 0.042
    assert {key: risk[key] for key in risk if key == "measured_over"} == field


@pytest.mark.parametrize(("history", "span", "_measured_words"), SPANS)
async def test_the_compliance_report_asked_for_gives_the_span_of_each_risk(
    history, span, _measured_words, client, all_agents, memory_telemetry_store,
):
    await _measured(await _slo(), 0.042, 2.0, history)

    report = (await client.post("/api/agents/slo-agent/generate-report", params={"service": SERVICE})).json()["data"]

    [risk] = report["top_risks"]
    assert {key: risk[key] for key in risk if key == "measured_over"} == _field(span)


async def test_the_compliance_report_asked_for_gives_no_span_over_no_data(client, all_agents, memory_telemetry_store):
    """A budget with no data is no figure, so the report has no risk for it, and nothing gives its span."""
    await _measured(await _slo(), 1.0, None, DAY_AND_A_BIT, has_data=False)

    report = (await client.post("/api/agents/slo-agent/generate-report", params={"service": SERVICE})).json()["data"]

    assert report["top_risks"] == []
    assert "measured_over" not in str(report)


# --- the SLO agent's active alerts --------------------------------------------------------------------------


@pytest.mark.parametrize(("span", "field"), [("1.1 of 30 days", {"measured_over": "1.1 of 30 days"}), (None, {})], ids=[
    "1.1 of 30 days", "the whole window",
])
async def test_an_active_alert_gives_the_span_beside_its_budget_left(span, field, heuristic_slo_agent):
    budget = {
        "slo_id": str(uuid.uuid4()), "slo_name": "pay", "service": SERVICE, "operation": "POST /pay", "slo_type": "availability",
        "budget_remaining": 0.62, "burn_rate": 14.4, **({"budget_span": span} if span else {}),
        "burn_alerts": [{
            "severity": "critical", "threshold": 14.4, "long_window_hours": 1, "short_window_minutes": 5,
            "long_burn_rate": 15.0, "short_burn_rate": 15.0,
        }],
    }

    await heuristic_slo_agent.act_on_decided(await heuristic_slo_agent._decide_burn_rate_alerts([budget]))

    [alert] = heuristic_slo_agent.memory.get("active_alerts")
    assert alert["budget_remaining"] == 0.62
    assert {key: alert[key] for key in alert if key == "measured_over"} == field


# --- Ask Agent's context --------------------------------------------------------------------------------------


async def test_ask_agents_context_gives_no_span_over_no_data(memory_telemetry_store):
    await _measured(await _slo(), 1.0, None, DAY_AND_A_BIT, has_data=False)

    context, _, _ = await _gather_context("how is the slo budget?")

    [row] = context["slos"]
    assert "measured_over" not in row
