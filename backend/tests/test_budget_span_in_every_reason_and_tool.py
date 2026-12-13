"""Every budget left the agents say or their tools return gives its span when that is shorter than the window.

    in a sentence         ──▶ "Budget at 17.7% (measured over 1.1 of 30 days) -- bug fixes only, …"
    a figure in brackets  ──▶ "Budget critically low (4.2% remaining, measured over 1.1 of 30 days) -- …"
    one answer            ──▶ the span once, after its first budget figure
    data                  ──▶ measured_over: "1.1 of 30 days", the field left out over the whole window
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agenttel_server.agents.coordinator import AgentMessage, coordinator
from agenttel_server.agents.error_budget.agent import ErrorBudgetAgent
from agenttel_server.agents.error_budget.tools import (
    DeploySafetyInput,
    ErrorBudgetStatusInput,
    _tool_check_deploy_safety,
    _tool_get_budget_status,
)
from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.agents.slo.tools import (
    SLOBudgetStatusInput,
    SLOComplianceInput,
    _tool_get_slo_compliance,
)
from agenttel_server.agents.slo.tools import _tool_get_budget_status as _slo_budget_status
from agenttel_server.data.storage import storage
from agenttel_server.models.capabilities import ToolCallContext
from agenttel_server.models.slo import SloBudget, SloDefinition, SloType
from agenttel_server.ws.events import event_bus
from tests.sli_traffic import OPERATION, SERVICE

DAY_AND_A_BIT = timedelta(hours=26.4)  # "1.1 of 30 days"
# How much history a budget has, the span in data, and what follows its figure in a sentence: None is the whole window
SPANS = [
    pytest.param(DAY_AND_A_BIT, "1.1 of 30 days", " (measured over 1.1 of 30 days)", id="1.1 of 30 days"),
    pytest.param(timedelta(hours=18.2), "18 hours of 30 days", " (measured over 18 hours of 30 days)", id="18 hours of 30 days"),
    pytest.param(None, None, "", id="the whole window"),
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


# --- a budget figure already in brackets: the span goes inside, after a comma -----------------------------


async def test_the_red_deploy_reason_gives_the_span_inside_its_brackets(memory_telemetry_store):
    await _measured(await _slo(), 0.042, 3.1, DAY_AND_A_BIT)

    answer = await ErrorBudgetAgent().handle_message(_message("can_deploy", service=SERVICE))

    assert answer["reason"].startswith(
        "Budget critically low (4.2% remaining, measured over 1.1 of 30 days) -- deployment freeze pending.",
    )


async def test_the_breach_forecast_gives_the_span_inside_its_brackets(monkeypatch, memory_telemetry_store):
    from agenttel_server.agents.slo.tools import ForecastBreachInput, _tool_forecast_slo_breach

    slo = await _slo()
    await _measured(slo, 0.177, 2.0, DAY_AND_A_BIT, exhaustion_hours=30.0, firing_alert={"severity": "high", "long_burn_rate": 2.0})
    _answered_by(monkeypatch, SloAgent())

    output = await _tool_forecast_slo_breach(ForecastBreachInput(service=SERVICE), CONTEXT)

    assert output.to_synthesis().evidence == [
        f"SLO forecast: {slo.name} will breach in 30.0h (burn rate 2.0x, 17.7% budget left, measured over 1.1 of 30 days)",
    ]


# --- one answer gives the span once, after its first budget figure -------------------------------------


@pytest.mark.parametrize(("history", "span", "_measured_words"), SPANS)
async def test_the_red_deploy_answer_gives_the_span_once_after_its_first_budget_figure(
    history, span, _measured_words, monkeypatch, memory_telemetry_store,
):
    await _measured(await _slo(), 0.042, 3.1, history)
    _answered_by(monkeypatch, ErrorBudgetAgent())

    output = await _tool_check_deploy_safety(DeploySafetyInput(service=SERVICE), CONTEXT)

    [line] = output.to_synthesis().evidence
    inside = f", measured over {span}" if span else ""
    assert line.startswith(f"Deploy is blocked for checkout because Budget critically low (4.2% remaining{inside}) -- ")
    assert line.endswith(" Error budget has 4% remaining.")
    assert line.count("measured over") == (1 if span else 0)


@pytest.mark.parametrize(("history", "span", "measured"), SPANS)
async def test_a_deploy_answer_whose_reason_gives_no_figure_gives_the_span_after_the_budget_left(
    history, span, measured, monkeypatch, memory_telemetry_store,
):
    """A freeze a person started: its reason is their words, so the first budget figure is the answer's own."""
    await _measured(await _slo(), 0.3, 0.5, history)
    await storage.start_deploy_freeze(SERVICE, reason="by hand", started_by="sam")
    _answered_by(monkeypatch, ErrorBudgetAgent())

    output = await _tool_check_deploy_safety(DeploySafetyInput(service=SERVICE), CONTEXT)

    assert output.to_synthesis().evidence == [
        f"Deploy is blocked for checkout because Deployment freeze started by sam: by hand. Error budget has 30% remaining{measured}.",
    ]


# --- the deploy reasons in every zone -------------------------------------------------------------------


@pytest.mark.parametrize(("history", "span", "measured"), SPANS)
@pytest.mark.parametrize(("left", "reason"), [
    (0.82, "Budget healthy at 82.0%{measured} -- deploy freely"),
    (0.40, "Budget at 40.0%{measured} -- deploy with approval. "),
    (0.177, "Budget at 17.7%{measured} -- bug fixes only, approval required. "),
], ids=["green", "yellow", "orange"])
async def test_the_deploy_reason_gives_the_span_after_its_budget_figure_in_every_zone(
    left, reason, history, span, measured, memory_telemetry_store,
):
    await _measured(await _slo(), left, 0.1, history)

    answer = await ErrorBudgetAgent().handle_message(_message("can_deploy", service=SERVICE))

    assert answer["reason"].startswith(reason.format(measured=measured)), answer["reason"]
    assert answer["reason"].count("measured over") == (1 if span else 0)
    assert answer.get("measured_over") == span


@pytest.mark.parametrize(("history", "span", "measured"), SPANS)
async def test_the_green_deploy_reason_with_a_critical_forecast_gives_the_span_after_its_budget_figure(
    history, span, measured, memory_telemetry_store,
):
    await _measured(
        await _slo(), 0.869, 15.0, history, exhaustion_hours=43.2, firing_alert={"severity": "critical", "long_burn_rate": 15.0},
    )

    answer = await ErrorBudgetAgent().handle_message(_message("can_deploy", service=SERVICE))

    assert answer["reason"].startswith(f"Budget at 86.9%{measured}. "), answer["reason"]


# --- the Error Budget agent's budget status tool ----------------------------------------------------------


@pytest.mark.parametrize(("history", "span", "measured"), SPANS)
async def test_the_budget_status_tool_gives_the_span_after_each_budget_left(
    history, span, measured, monkeypatch, memory_telemetry_store,
):
    slo = await _slo()
    await _measured(slo, 0.042, 3.1, history)
    quiet = await _slo(operation="GET /quiet")
    await _measured(quiet, 1.0, None, history, has_data=False)  # no budget: no figure for a span to cover
    _answered_by(monkeypatch, ErrorBudgetAgent())

    output = await _tool_get_budget_status(ErrorBudgetStatusInput(service=SERVICE), CONTEXT)

    entries = {entry.slo_id: entry for entry in output.budgets}
    assert entries[slo.id].measured_over == span
    assert entries[quiet.id].measured_over is None
    dumped = {entry["slo_id"]: entry for entry in output.model_dump()["budgets"]}
    assert ("measured_over" in dumped[slo.id]) is (span is not None)
    assert "measured_over" not in dumped[quiet.id]
    [line] = [e for e in output.to_synthesis().evidence if slo.name in e]
    assert line.startswith(f"Error budget for {slo.name}: critical, 4% remaining{measured}, consuming budget "), line


async def test_the_budget_status_tool_gives_the_span_in_its_slos_own_window(monkeypatch, memory_telemetry_store):
    slo = await _slo(window_days=7)
    await _measured(slo, 0.042, 3.1, DAY_AND_A_BIT)
    _answered_by(monkeypatch, ErrorBudgetAgent())

    output = await _tool_get_budget_status(ErrorBudgetStatusInput(service=SERVICE), CONTEXT)

    [entry] = output.budgets
    assert entry.measured_over == "1.1 of 7 days"


@pytest.mark.parametrize(("history", "span", "_measured_words"), SPANS)
async def test_the_budget_status_of_one_slo_gives_the_span_beside_its_budget(
    history, span, _measured_words, memory_telemetry_store,
):
    slo = await _slo()
    await _measured(slo, 0.042, 3.1, history)

    answer = await ErrorBudgetAgent().handle_message(_message("budget_status", slo_id=slo.id))

    assert answer["budget"].get("measured_over") == span
    assert ("measured_over" in answer["budget"]) is (span is not None)


@pytest.mark.parametrize(("history", "span", "_measured_words"), SPANS)
async def test_the_slo_agents_budget_status_of_one_slo_gives_the_span_beside_its_budget(
    history, span, _measured_words, monkeypatch, memory_telemetry_store,
):
    slo = await _slo()
    await _measured(slo, 0.042, 3.1, history)
    _answered_by(monkeypatch, SloAgent())

    output = await _slo_budget_status(SLOBudgetStatusInput(slo_id=slo.id), CONTEXT)

    assert output.budget is not None
    assert output.budget.get("measured_over") == span
    assert ("measured_over" in output.budget) is (span is not None)


@pytest.mark.parametrize("asked", ["one SLO", "its service"])
@pytest.mark.parametrize("agent", [ErrorBudgetAgent, SloAgent], ids=["the Error Budget agent", "the SLO agent"])
async def test_a_budget_with_no_data_gives_no_span_in_either_agents_budget_status(agent, asked, memory_telemetry_store):
    """No data: no figure for a span to cover, however the budget status is asked for."""
    quiet = await _slo(operation="GET /quiet")
    await _measured(quiet, 1.0, None, DAY_AND_A_BIT, has_data=False)

    if asked == "one SLO":
        answer = await agent().handle_message(_message("budget_status", slo_id=quiet.id))
        assert "measured_over" not in answer["budget"]
    else:
        answer = await agent().handle_message(_message("budget_status", service=SERVICE))
        [entry] = answer["budgets"]
        assert "measured_over" not in entry


# --- the budget report's per-SLO entries ----------------------------------------------------------------


async def test_the_budget_reports_entry_for_each_slo_gives_its_own_span(memory_telemetry_store):
    short = await _slo()
    await _measured(short, 0.042, 3.1, DAY_AND_A_BIT)
    whole = await _slo(operation="GET /cart")
    await _measured(whole, 0.9, 0.1, None)
    week = await _slo(operation="GET /", window_days=7)
    await _measured(week, 0.5, 0.1, timedelta(hours=18.2))
    quiet = await _slo(operation="GET /quiet")
    await _measured(quiet, 1.0, None, DAY_AND_A_BIT, has_data=False)

    answer = await ErrorBudgetAgent().handle_message(_message("budget_report"))

    [service] = answer["services"]
    entries = {entry["slo_id"]: entry for entry in service["slos"]}
    assert entries[short.id]["measured_over"] == "1.1 of 30 days"
    assert entries[week.id]["measured_over"] == "18 hours of 7 days"
    assert "measured_over" not in entries[whole.id]
    assert "measured_over" not in entries[quiet.id]  # no budget: no figure for a span to cover


# --- the SLO agent's budget_alert data ------------------------------------------------------------------


@pytest.mark.parametrize(("span", "field"), [("1.1 of 30 days", {"measured_over": "1.1 of 30 days"}), (None, {})], ids=["1.1 of 30 days", "the whole window"])
async def test_the_budget_alerts_data_gives_the_span_beside_its_budget_left(span, field, heuristic_slo_agent, monkeypatch):
    published: list[tuple[str, dict]] = []

    async def publish(event_type, data, **_kw):
        published.append((event_type, data))

    monkeypatch.setattr(event_bus, "publish", publish)
    budget = {
        "slo_id": str(uuid.uuid4()), "slo_name": "pay", "service": SERVICE, "operation": "POST /pay", "slo_type": "availability",
        "budget_remaining": 0.62, "burn_rate": 14.4, **({"budget_span": span} if span else {}),
        "burn_alerts": [{
            "severity": "critical", "threshold": 14.4, "long_window_hours": 1, "short_window_minutes": 5,
            "long_burn_rate": 15.0, "short_burn_rate": 15.0,
        }],
    }

    await heuristic_slo_agent.act_on_decided(await heuristic_slo_agent._decide_burn_rate_alerts([budget]))

    [data] = [data for event_type, data in published if event_type == "budget_alert"]
    assert data["budget_remaining"] == 0.62
    assert {key: data[key] for key in data if key == "measured_over"} == field


# --- the SLO agent's compliance tool --------------------------------------------------------------------


@pytest.mark.parametrize(("history", "span", "_measured_words"), SPANS)
async def test_the_compliance_tools_risks_give_the_span_beside_their_budget_left(
    history, span, _measured_words, memory_telemetry_store,
):
    await _measured(await _slo(), 0.042, 2.0, history)

    output = await _tool_get_slo_compliance(SLOComplianceInput(service=SERVICE), CONTEXT)

    [risk] = output.top_risks
    assert risk.measured_over == span
    assert ("measured_over" in output.model_dump()["top_risks"][0]) is (span is not None)
