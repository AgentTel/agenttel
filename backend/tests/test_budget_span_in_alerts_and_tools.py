"""A budget left that covers less than its SLO's window says so in the SLO agent's burn alert, and in what the
agents' tools and Ask Agent give a person or the model.

    burn alert, its line, its result ──▶ "… with 62.0% of its budget left (measured over 1.1 of 30 days). …"
    tools' sentences                 ──▶ "Error budget has 4% remaining (measured over 1.1 of 30 days)."
    data (tools' output, a report's
    min_budget, Ask Agent's context) ──▶ measured_over: "1.1 of 30 days", the field left out over the whole window

The span is the SLO page's (platform/slo/windows.py coverage_span), measured up to when the budget was, read
from the budgets the agents already read.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agenttel_server.agents.coordinator import AgentMessage, coordinator
from agenttel_server.agents.error_budget.agent import ErrorBudgetAgent
from agenttel_server.agents.error_budget.tools import (
    BudgetReportInput,
    BudgetReportOutput,
    BudgetReportServiceEntry,
    DeploySafetyInput,
    DeploySafetyOutput,
    _tool_check_deploy_safety,
    _tool_get_budget_report,
)
from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.agents.slo.correlation import correlate_incidents_with_budgets
from agenttel_server.agents.slo.tools import (
    ForecastBreachInput,
    SLOBudgetStatusInput,
    _tool_forecast_slo_breach,
    _tool_get_budget_status,
)
from agenttel_server.api.chat import _gather_context
from agenttel_server.data.storage import storage
from agenttel_server.models.audit import AuditQuery
from agenttel_server.models.capabilities import ToolCallContext
from agenttel_server.models.slo import SloBudget, SloDefinition, SloType
from agenttel_server.platform.slo.windows import coverage_span
from tests.alert_text import figures_of
from tests.sli_traffic import OPERATION, SERVICE, save_slo, seed_operation, write_traffic

DAY_AND_A_BIT = timedelta(hours=26.4)  # "1.1 of 30 days"
# A week's window: each span is said in its own SLO's window, never in 30 days
WEEK = pytest.param(7, DAY_AND_A_BIT, "1.1 of 7 days", " (measured over 1.1 of 7 days)", id="1.1 of 7 days")
# How much history a budget has, the span in data, and what follows its figure in words: None is the whole window
SPANS = [
    pytest.param(DAY_AND_A_BIT, "1.1 of 30 days", " (measured over 1.1 of 30 days)", id="1.1 of 30 days"),
    pytest.param(timedelta(hours=18.2), "18 hours of 30 days", " (measured over 18 hours of 30 days)", id="18 hours of 30 days"),
    pytest.param(None, None, "", id="the whole window"),
]
WORDS = [
    pytest.param("1.1 of 30 days", " (measured over 1.1 of 30 days)", id="1.1 of 30 days"),
    pytest.param(None, "", id="the whole window"),
]
CONTEXT = ToolCallContext(tenant_id="ignored", caller_agent_id="chat")


async def _slo(*, operation: str = OPERATION, window_days: int = 30) -> SloDefinition:
    slo = SloDefinition(
        id=str(uuid.uuid4()), name=f"{SERVICE}-availability-{operation}", service_name=SERVICE,
        operation_name=operation, slo_type=SloType.AVAILABILITY, target=0.999, window_days=window_days,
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


def _answered_by(monkeypatch, agent) -> None:
    """A tool's question goes to ``agent``, answered as the coordinator would."""

    async def ask(message: AgentMessage) -> SimpleNamespace:
        return SimpleNamespace(data=await agent.handle_message(message), success=True, status="ok", error=None)

    monkeypatch.setattr(coordinator, "send", ask)


def _message(query: str, **params: object) -> AgentMessage:
    return AgentMessage(from_agent="t", to_agent="agent", query=query, params=params)


# --- the SLO agent's burn alert -------------------------------------------------------------------------


def _firing(*, span: str | None = None, operation: str = "POST /pay", left: float = 0.62) -> dict[str, object]:
    """An SLO on checkout as observe() gives it, its 1 h row firing at 15×, its budget covering ``span`` of its
    window (None: all of it)."""
    return {
        "slo_id": str(uuid.uuid4()), "slo_name": f"{SERVICE}-availability-{operation}", "service": SERVICE,
        "operation": operation, "slo_type": "availability", "budget_remaining": left, "burn_rate": 14.4,
        **({"budget_span": span} if span else {}),
        "burn_alerts": [{
            "severity": "critical", "threshold": 14.4, "long_window_hours": 1, "short_window_minutes": 5,
            "long_burn_rate": 15.0, "short_burn_rate": 15.0,
        }],
    }


async def _alerted(agent: SloAgent, budgets: list[dict[str, object]]):
    """The alert the SLO agent raises on these budgets, run as it runs: its notice, its line in the activity
    (its audit row's description), and the action's result."""
    [done] = await agent.act_on_decided(await agent._decide_burn_rate_alerts(budgets))
    [record] = await storage.list_notifications(limit=None)
    rows = (await storage.query_audit_entries(AuditQuery(action_types=("burn_rate_alert",)), limit=5)).entries
    return record.subject, record.body, [row.description for row in rows], done.result


@pytest.mark.parametrize(("span", "measured"), WORDS)
async def test_a_burn_alert_says_what_its_budget_covers(span, measured, heuristic_slo_agent):
    subject, body, lines, result = await _alerted(heuristic_slo_agent, [_firing(span=span)])

    assert subject == "POST /pay on checkout is burning its availability budget"
    assert figures_of(body) == f"Burning at 15× over the last hour, with 62.0% of its budget left{measured}. Severity: critical."
    assert lines == [
        f"POST /pay availability is burning at 15× over the last hour, with 62.0% of its budget left{measured}. Severity: critical.",
    ]
    assert result.endswith(f"62.0% budget remaining{measured}")


@pytest.mark.parametrize(("span", "measured"), WORDS)
async def test_a_burn_alert_counting_its_slos_says_what_the_worsts_budget_covers(span, measured, heuristic_slo_agent):
    budgets = [_firing(span=span), _firing(operation="GET /cart", span="18 hours of 30 days"), _firing(operation="GET /")]

    subject, body, _lines, _result = await _alerted(heuristic_slo_agent, budgets)

    assert subject == "3 SLOs on checkout are burning their budgets"
    assert body.startswith(
        f"POST /pay availability is burning at 15× over the last hour, with 62.0% of its budget left{measured}. "
        "Severity: critical. Also burning: ",
    )


async def test_a_burn_alert_from_the_store_says_the_span_its_budget_was_measured_over(heuristic_slo_agent, memory_telemetry_store):
    """Less history than the window: the alert reads the span from the budget it measured, as the SLO page does."""
    await seed_operation()
    slo = await save_slo(SloType.AVAILABILITY, 0.999)
    now = datetime.now(timezone.utc)
    for minutes in range(1, 60, 4):
        await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=20, at=now - timedelta(minutes=minutes))

    [action] = [a for a in await heuristic_slo_agent.run_cycle() if a.action_type == "burn_rate_alert"]

    budget = await storage.get_slo_budget(slo.id)
    span = coverage_span(budget.covered_from, slo.window_days, budget.computed_at)
    assert span is not None
    assert action.params["budget_span"] == span
    [record] = [n for n in await storage.list_notifications(limit=None) if n.event_type == "slo_alert"]
    assert figures_of(record.body) == f"Burning at 20× over the last hour, with 0% of its budget left (measured over {span}). Severity: critical."


# --- the SLO agent's incident impact --------------------------------------------------------------------


@pytest.mark.parametrize(("span", "measured"), WORDS)
async def test_an_incidents_budget_impact_says_what_the_budget_covers(span, measured):
    budgets = [{**_firing(span=span), "slo_name": "pay"}]
    incidents = [{"id": "i1", "title": "Pay down", "severity": "high", "service_name": SERVICE}]

    [action] = SloAgent()._decide_incident_correlations(correlate_incidents_with_budgets(incidents, budgets))

    assert action.description.endswith(f"Burn rate: 14.4x, Budget remaining: 62.0%{measured}.")
    assert action.params.get("budget_span") == span


# --- the SLO agent's tools ------------------------------------------------------------------------------


@pytest.mark.parametrize(("history", "span", "measured"), SPANS)
async def test_the_slo_budget_tool_says_what_each_budget_covers(history, span, measured, monkeypatch, memory_telemetry_store):
    slo = await _slo()
    await _measured(slo, 0.042, 2.0, history)
    _answered_by(monkeypatch, SloAgent())

    output = await _tool_get_budget_status(SLOBudgetStatusInput(service=SERVICE), CONTEXT)

    [item] = output.budgets
    assert item.measured_over == span
    assert "measured_over" in item.model_dump() if span else "measured_over" not in item.model_dump()
    [line] = output.to_synthesis().evidence
    assert line.startswith(f"SLO: {slo.name} -- 4% remaining{measured}, burn ")


@pytest.mark.parametrize(("history", "span", "measured"), SPANS)
async def test_the_breach_forecast_says_what_each_budget_covers(history, span, measured, monkeypatch, memory_telemetry_store):
    slo = await _slo()
    await _measured(slo, 0.177, 2.0, history, exhaustion_hours=30.0, firing_alert={"severity": "high", "long_burn_rate": 2.0})
    _answered_by(monkeypatch, SloAgent())

    output = await _tool_forecast_slo_breach(ForecastBreachInput(service=SERVICE), CONTEXT)

    [forecast] = output.forecasts
    assert forecast.measured_over == span
    assert ("measured_over" in output.model_dump()["forecasts"][0]) is (span is not None)
    [line] = output.to_synthesis().evidence
    inside = f", measured over {span}" if span else ""
    assert line == f"SLO forecast: {slo.name} will breach in 30.0h (burn rate 2.0x, 17.7% budget left{inside})"


async def test_the_breach_forecast_gives_no_span_without_a_figure(monkeypatch):
    """No data: no figure for a span to cover."""

    async def ask(_message):
        return SimpleNamespace(data={"budgets": [{"slo_name": "b", "budget_remaining": None, "has_data": False, "measured_over": "1.1 of 30 days"}]})

    monkeypatch.setattr(coordinator, "send", ask)
    output = await _tool_forecast_slo_breach(ForecastBreachInput(service=SERVICE), CONTEXT)

    [forecast] = output.forecasts
    assert (forecast.budget_remaining_pct, forecast.measured_over) == (None, None)


# --- the Error Budget agent's deploy check and report ---------------------------------------------------


@pytest.mark.parametrize(("history", "span", "measured"), SPANS)
async def test_the_deploy_check_says_what_the_budget_covers(history, span, measured, memory_telemetry_store):
    await _measured(await _slo(), 0.042, 3.1, history)

    answer = await ErrorBudgetAgent().handle_message(_message("can_deploy", service=SERVICE))

    inside = f", measured over {span}" if span else ""
    assert answer["reason"].startswith(f"Budget critically low (4.2% remaining{inside}) -- deployment freeze pending.")
    assert answer.get("measured_over") == span
    assert ("measured_over" in answer) is (span is not None)


@pytest.mark.parametrize(("history", "span", "measured"), SPANS)
async def test_the_deploy_check_on_a_frozen_service_gives_the_span_of_its_budget(history, span, measured, memory_telemetry_store):
    await _measured(await _slo(), 0.3, 0.5, history)
    await storage.start_deploy_freeze(SERVICE, reason="r", started_by="sam")

    answer = await ErrorBudgetAgent().handle_message(_message("can_deploy", service=SERVICE))

    assert (answer["can_deploy"], answer["budget_remaining"], answer.get("measured_over")) == (False, 0.3, span)
    assert ("measured_over" in answer) is (span is not None)


@pytest.mark.parametrize(("history", "span", "measured"), SPANS)
async def test_the_deploy_tool_says_what_the_budget_covers(history, span, measured, monkeypatch, memory_telemetry_store):
    await _measured(await _slo(), 0.042, 3.1, history)
    _answered_by(monkeypatch, ErrorBudgetAgent())

    output = await _tool_check_deploy_safety(DeploySafetyInput(service=SERVICE), CONTEXT)

    assert output.measured_over == span
    assert ("measured_over" in output.model_dump()) is (span is not None)
    [line] = output.to_synthesis().evidence
    # Its reason gives the first budget figure and the span with it: the answer gives the span once
    assert line.endswith(" Error budget has 4% remaining.")
    assert line.count("measured over") == (1 if span else 0)


@pytest.mark.parametrize(("span", "measured"), WORDS)
def test_a_safe_deploy_says_what_the_budget_covers(span, measured):
    output = DeploySafetyOutput(service=SERVICE, can_deploy=True, reason="r", zone="green", budget_remaining=0.82, measured_over=span)

    assert output.to_synthesis().evidence == [f"Deploy is safe for checkout. Error budget is healthy with 82% remaining{measured}."]


@pytest.mark.parametrize(("span", "measured"), WORDS)
def test_a_blocked_deploy_says_what_the_budget_covers(span, measured):
    output = DeploySafetyOutput(service=SERVICE, can_deploy=False, reason="frozen", zone="red", budget_remaining=0.04, measured_over=span)

    assert output.to_synthesis().evidence == [f"Deploy is blocked for checkout because frozen. Error budget has 4% remaining{measured}."]


@pytest.mark.parametrize(("history", "span", "measured"), SPANS)
async def test_the_budget_report_gives_the_span_of_each_services_least_budget(history, span, measured, monkeypatch, memory_telemetry_store):
    """The service's least budget left is its tightest SLO's, so its span is that SLO's, not the shortest history."""
    await _measured(await _slo(), 0.042, 3.1, history)
    await _measured(await _slo(operation="GET /cart"), 0.9, 0.1, timedelta(hours=2))  # more left, a shorter history
    _answered_by(monkeypatch, ErrorBudgetAgent())

    output = await _tool_get_budget_report(BudgetReportInput(), CONTEXT)

    [service] = output.services
    assert service.measured_over == span
    assert ("measured_over" in output.model_dump()["services"][0]) is (span is not None)
    [line] = output.to_synthesis().evidence
    form = f"measured_over={span}, " if span else ""
    assert line == f"ErrorBudget: checkout -- zone=red, min_budget=4%, {form}frozen=False"


def test_the_budget_reports_line_with_no_zone_has_no_span():
    output = BudgetReportOutput(services=[BudgetReportServiceEntry(service=SERVICE, min_budget_remaining=None, zone=None)])

    assert output.to_synthesis().evidence == ["ErrorBudget: checkout -- zone=None, min_budget=none setting a zone, frozen=False"]


# --- Ask Agent's context --------------------------------------------------------------------------------


@pytest.mark.parametrize(("history", "span", "measured"), SPANS)
async def test_ask_agents_context_gives_the_span_each_budget_covers(history, span, measured, memory_telemetry_store):
    slo = await _slo()
    await _measured(slo, 0.958, 0.5, history)

    context, _, _ = await _gather_context("how is the slo budget?")

    [row] = context["slos"]
    assert row == {
        "name": slo.name, "statement": slo.statement, "budget_remaining": "95.8%",
        **({"measured_over": span} if span else {}), "burn": "0.50×",
    }
    assert "(measured over" not in str(context)  # a field, not words


# --- each span in its own SLO's window, and the paths every zone takes ----------------------------------


@pytest.mark.parametrize(("window_days", "history", "span", "measured"), [WEEK])
async def test_a_burn_alert_from_the_store_says_the_span_in_its_slos_own_window(
    window_days, history, span, measured, heuristic_slo_agent, memory_telemetry_store,
):
    """A week's SLO with less than a day of history: the alert's span is of 7 days, as observe() measured it."""
    await seed_operation()
    slo = await _slo(window_days=window_days)
    now = datetime.now(timezone.utc)
    for minutes in range(1, 60, 4):
        await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=20, at=now - timedelta(minutes=minutes))

    [action] = [a for a in await heuristic_slo_agent.run_cycle() if a.action_type == "burn_rate_alert"]

    budget = await storage.get_slo_budget(slo.id)
    expected = coverage_span(budget.covered_from, 7, budget.computed_at)
    assert expected is not None and expected.endswith(" of 7 days")
    assert action.params["budget_span"] == expected


@pytest.mark.parametrize(("window_days", "history", "span", "measured"), [WEEK])
async def test_the_slo_budget_tool_says_the_span_in_its_slos_own_window(
    window_days, history, span, measured, monkeypatch, memory_telemetry_store,
):
    slo = await _slo(window_days=window_days)
    await _measured(slo, 0.042, 2.0, history)
    _answered_by(monkeypatch, SloAgent())

    output = await _tool_get_budget_status(SLOBudgetStatusInput(service=SERVICE), CONTEXT)

    [item] = output.budgets
    assert item.measured_over == span
    [line] = output.to_synthesis().evidence
    assert line.startswith(f"SLO: {slo.name} -- 4% remaining{measured}, burn ")


@pytest.mark.parametrize(("window_days", "history", "span", "measured"), [WEEK])
async def test_the_deploy_check_says_the_span_in_its_slos_own_window(window_days, history, span, measured, memory_telemetry_store):
    await _measured(await _slo(window_days=window_days), 0.042, 3.1, history)

    answer = await ErrorBudgetAgent().handle_message(_message("can_deploy", service=SERVICE))

    inside = f", measured over {span}" if span else ""
    assert answer["reason"].startswith(f"Budget critically low (4.2% remaining{inside}) -- deployment freeze pending.")
    assert answer["measured_over"] == span


@pytest.mark.parametrize(("window_days", "history", "span", "measured"), [WEEK])
async def test_the_budget_report_says_the_span_in_its_slos_own_window(
    window_days, history, span, measured, monkeypatch, memory_telemetry_store,
):
    await _measured(await _slo(window_days=window_days), 0.042, 3.1, history)
    _answered_by(monkeypatch, ErrorBudgetAgent())

    output = await _tool_get_budget_report(BudgetReportInput(), CONTEXT)

    [service] = output.services
    assert service.measured_over == span


@pytest.mark.parametrize(("window_days", "history", "span", "measured"), [WEEK])
async def test_ask_agents_context_says_the_span_in_its_slos_own_window(window_days, history, span, measured, memory_telemetry_store):
    slo = await _slo(window_days=window_days)
    await _measured(slo, 0.958, 0.5, history)

    context, _, _ = await _gather_context("how is the slo budget?")

    [row] = context["slos"]
    assert (row["name"], row["budget_remaining"], row["measured_over"]) == (slo.name, "95.8%", span)


@pytest.mark.parametrize(("history", "span", "measured"), SPANS)
@pytest.mark.parametrize("left", [0.82, 0.40, 0.22, 0.042], ids=["green", "yellow", "orange", "red"])
async def test_the_deploy_tool_says_what_the_budget_covers_in_every_zone(
    left, history, span, measured, monkeypatch, memory_telemetry_store,
):
    """Safe or blocked, the deploy tool's sentence on the budget left says its span, whatever the zone."""
    await _measured(await _slo(), left, 0.1, history)
    _answered_by(monkeypatch, ErrorBudgetAgent())

    output = await _tool_check_deploy_safety(DeploySafetyInput(service=SERVICE), CONTEXT)

    assert output.measured_over == span
    [line] = output.to_synthesis().evidence
    if output.can_deploy:
        assert line == f"Deploy is safe for checkout. Error budget is healthy with {left:.0%} remaining{measured}."
    else:  # red: its reason gives the span after the first budget figure, so the answer's own figure doesn't
        assert line.endswith(f" Error budget has {left:.0%} remaining.")
        assert line.count("measured over") == (1 if span else 0)


async def test_the_budget_reports_span_is_of_the_least_budget_that_sets_a_zone(monkeypatch, memory_telemetry_store):
    """A budget still warming up sets no zone, so a service's least budget left, and its span, are of the
    budgets that do, however little the warming one has left."""
    await _measured(await _slo(), 0.30, 0.5, DAY_AND_A_BIT)
    await _measured(await _slo(operation="GET /cart"), 0.01, 3.0, timedelta(hours=18.2), warming_up=True)
    _answered_by(monkeypatch, ErrorBudgetAgent())

    output = await _tool_get_budget_report(BudgetReportInput(), CONTEXT)

    [service] = output.services
    assert (service.min_budget_remaining, service.measured_over) == (0.30, "1.1 of 30 days")
