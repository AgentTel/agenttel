"""What says there's no burn rate says "served" of an SLO whose last hour served none while its calls went on.

    measure ─▶ SloBudget.served_none_last_hour ─▶ the Error Budget forecast, "No requests served in the
                                                   last hour, so there is no rate to project"
                                              ─▶ burn_words, in the agents' tool evidence and chat

An SLO that reads No data (stopped_serving) sets no zone, so no forecast is about it: the forecast reaches
an operation that stopped serving in the hours before its window empties, while it still has a budget.
"""

from __future__ import annotations

from agenttel_server.agents.error_budget import agent as agent_module
from agenttel_server.agents.error_budget import tools as eb_tools
from agenttel_server.agents.error_budget.forecasting import forecast_exhaustion, service_forecast
from agenttel_server.agents.error_budget.service_budgets import summarize
from agenttel_server.agents.error_budget.tools import ErrorBudgetEntry, ErrorBudgetStatusOutput
from agenttel_server.agents.slo import tools as slo_tools
from agenttel_server.agents.slo.tools import SLOBudgetItem, SLOBudgetStatusOutput
from agenttel_server.api.chat import _gather_context
from agenttel_server.data.storage import storage
from agenttel_server.models.capabilities import ToolCallContext
from agenttel_server.models.slo import SloBudget, SloDefinition, SloType
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.slo.windows import burn_words
from tests.test_freeze_request_closing import SERVICE, _agent, _no_llm, _slo

SERVED_NONE = "No requests served in the last hour, so there is no rate to project"


def _definition(slo_id: str) -> SloDefinition:
    return SloDefinition(id=slo_id, name=f"{slo_id} availability", service_name="s", slo_type=SloType.AVAILABILITY, target=0.999)


def test_the_forecast_says_served_of_an_hour_that_served_none():
    assert forecast_exhaustion(0.5, None, 30, served_none=True)["summary"] == SERVED_NONE
    assert forecast_exhaustion(0.5, None, 30, slo_name="POST /pay", served_none=True)["summary"] == f"POST /pay: {SERVED_NONE}"
    # Nothing called it: as it was
    assert forecast_exhaustion(0.5, None, 30)["summary"] == "No requests in the last hour, so there is no rate to project"


def test_a_services_forecast_is_its_forecast_slos():
    budgets = {
        "q": SloBudget(slo_id="q", budget_remaining=0.4, burn_rate=None, served_none_last_hour=True),
        "h": SloBudget(slo_id="h", budget_remaining=0.9, burn_rate=0.5),
    }
    sb = summarize([_definition("q"), _definition("h")], budgets)["s"]

    assert (sb.forecast_slo_id, sb.forecast_served_none) == ("q", True)
    assert service_forecast({**sb.__dict__})["summary"] == SERVED_NONE
    budgets["q"] = budgets["q"].model_copy(update={"served_none_last_hour": False})
    assert service_forecast({**summarize([_definition("q"), _definition("h")], budgets)["s"].__dict__})["summary"] == (
        "No requests in the last hour, so there is no rate to project"
    )


async def test_the_error_budget_agents_forecast_says_it(monkeypatch, memory_telemetry_store):
    monkeypatch.setattr(agent_module, "get_provider_for_scope", _no_llm)
    slo = await _slo()
    await storage.save_slo_budget(SloBudget(
        slo_id=slo.id, budget_remaining=0.6, burn_rate=None, bad=40.0, total=100_000.0, allowed_bad=100.0, served_none_last_hour=True,
    ))
    agent = _agent()

    analysis = await agent.reason(await agent.observe())

    assert analysis["forecasts"][SERVICE]["summary"] == SERVED_NONE


def test_burn_words_say_served_of_an_hour_that_served_none():
    assert burn_words(None, served_none=True) == "no requests served in the last hour"
    assert burn_words(None) == "no requests in the last hour"
    assert burn_words(2.0, served_none=True) == burn_words(2.0)


def test_the_agents_tools_say_it_of_such_an_slo():
    slo_tool = SLOBudgetStatusOutput(service="s", budgets=[
        SLOBudgetItem(slo_name="q", budget_remaining=0.4, burn_rate=None, served_none_last_hour=True),
        SLOBudgetItem(slo_name="i", budget_remaining=0.4, burn_rate=None),
    ])
    assert slo_tool.to_synthesis().evidence[:2] == [
        "SLO: q -- 40% remaining, no requests served in the last hour", "SLO: i -- 40% remaining, no requests in the last hour",
    ]
    eb_tool = ErrorBudgetStatusOutput(service="s", budgets=[
        ErrorBudgetEntry(slo_name="q", budget_remaining=0.4, burn_rate=None, zone="yellow", served_none_last_hour=True),
    ])
    assert "no requests served in the last hour" in eb_tool.to_synthesis().evidence[0]


async def _served_none(slo: SloDefinition) -> None:
    """40% left, and its last hour served none while its calls went on: no burn rate."""
    await storage.save_slo_budget(SloBudget(
        slo_id=slo.id, budget_remaining=0.4, burn_rate=None, bad=60.0, total=100_000.0, allowed_bad=100.0,
        served_none_last_hour=True,
    ))


async def test_the_slo_agents_budget_tool_says_it_from_the_saved_budget(heuristic_slo_agent):
    """Through the tool handler, the SLO agent's own budget_status answer and the evidence it builds: the
    flag has to come from the saved budget, not from a test's own output."""
    slo = await _slo()
    await _served_none(slo)

    out = await slo_tools._tool_get_budget_status(slo_tools.SLOBudgetStatusInput(service=SERVICE), ToolCallContext(tenant_id=get_tenant_id()))

    assert f"SLO: {slo.name} -- 40% remaining, no requests served in the last hour" in out.to_synthesis().evidence


async def test_the_error_budget_agents_budget_tool_says_it_from_the_saved_budget(monkeypatch, memory_telemetry_store):
    monkeypatch.setattr(agent_module, "get_provider_for_scope", _no_llm)
    _agent()  # its handler answers the tool
    slo = await _slo()
    await _served_none(slo)

    out = await eb_tools._tool_get_budget_status(eb_tools.ErrorBudgetStatusInput(service=SERVICE), ToolCallContext(tenant_id=get_tenant_id()))

    assert f"Error budget for {slo.name}: needs attention, 40% remaining, no requests served in the last hour" in out.to_synthesis().evidence


async def test_the_chats_slo_context_says_it_from_the_saved_budget():
    slo = await _slo()
    await _served_none(slo)

    context, _, _ = await _gather_context("how is the slo budget?")

    assert {
        "name": slo.name, "statement": slo.statement, "budget_remaining": "40.0%",
        "burn": "no requests served in the last hour",
    } in context["slos"]
