"""A budget that covers less than its SLO's window says so wherever the Error Budget agent states it.

A new SLO's budget is measured over the history so far (``SloBudget.covered_from``): on its second day a
short outage can read as 0% left. So every message that states a service's budget left says the span it
covers when that's less than the window, as the SLO page writes it:

    Its budget is down to 17.7% left (measured over 1.1 of 30 days): deploy fixes only.
    Its budget is down to 4.2% left (measured over 18 hours of 30 days), burning at 3.1× over the last hour.
    Its budget is back to 35.0% left.                        ◀ the whole window: nothing added

A service's budget is its tightest SLO's (the least left, of those that set a zone), so its span is that
SLO's: its own covered_from, in its own window, measured up to when its budget was. The span reads as
format.ts writes it; both suites read one table of cases (frontend/src/lib/__tests__/coverage-span-cases.json).
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agenttel_server.agents.error_budget import agent as budget_agent_module
from agenttel_server.agents.error_budget.agent import ErrorBudgetAgent
from agenttel_server.agents.error_budget.handlers import reasoning_opening
from agenttel_server.agents.error_budget.service_budgets import SetChange, summarize
from agenttel_server.agents.registry import agent_registry
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentConfig, AgentStatus
from agenttel_server.models.approval import ApprovalDecision
from agenttel_server.models.audit import AuditQuery
from agenttel_server.models.slo import SloBudget, SloDefinition, SloType
from agenttel_server.models.telemetry_store import SliSet
from agenttel_server.platform.approval import approval_workflow
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.policy import PolicyDecision, policy_engine
from tests.sli_traffic import OPERATION, SERVICE

CASES = json.loads((Path(__file__).parents[2] / "frontend" / "src" / "lib" / "__tests__" / "coverage-span-cases.json").read_text())

DAY_AND_A_BIT = timedelta(hours=26.4)  # "1.1 of 30 days"
UNDER_A_DAY = timedelta(hours=18.2)  # "18 hours of 30 days"
# How much history a budget has, and what follows its "{left} left": None is the whole window
SPANS = [
    pytest.param(DAY_AND_A_BIT, " (measured over 1.1 of 30 days)", id="1.1 of 30 days"),
    pytest.param(UNDER_A_DAY, " (measured over 18 hours of 30 days)", id="18 hours of 30 days"),
    pytest.param(None, "", id="the whole window"),
]

FREEZE = f"Deployment freeze recorded on {SERVICE}"
LIFT = f"Deployment freeze lifted on {SERVICE}"
WARNING = f"Budget warning on {SERVICE}"


# --- the span, as the SLO page writes it -------------------------------------------------------------


@pytest.mark.parametrize("case", CASES["cases"], ids=lambda case: case["name"])
def test_the_span_reads_as_the_slo_page_writes_it(case):
    """The same table format.ts's coverageSpan and measuredOver are pinned by."""
    from agenttel_server.platform.slo.windows import coverage_span, measured_over

    covered_from = datetime.fromisoformat(case["covered_from"]) if case["covered_from"] else None
    span = coverage_span(covered_from, case["window_days"], datetime.fromisoformat(CASES["now"]))

    assert span == case["span"]
    assert measured_over(span) == case["label"]


@pytest.mark.parametrize("case", CASES["cases"], ids=lambda case: case["name"])
def test_the_tables_short_form_is_the_same_span_in_a_budget_cells_units(case):
    """The table's ``short`` (format.ts coverageSpanShort, the budget cell's "1.1 of 30 d", "18 h of 30 d") is the
    span the agents' messages say, its units shortened: one table, one span, on both sides."""
    units = {"minute": "min", "minutes": "min", "hour": "h", "hours": "h", "day": "d", "days": "d"}
    span = case["span"]
    assert case["short"] == (None if span is None else " ".join(units.get(word, word) for word in span.split(" ")))


def test_the_table_has_each_way_a_span_reads():
    spans = [case["span"] for case in CASES["cases"]]
    assert {"1.1 of 30 days", "18 hours of 30 days"} <= set(spans)  # a day and a bit, and under a day in hours
    assert None in spans  # the whole window
    assert any(s and "minute" in s for s in spans) and any(s and s.endswith("of 1 day") for s in spans)


# --- the agent's notices -----------------------------------------------------------------------------


def _no_llm(*_a, **_k):
    raise RuntimeError("no LLM in this test")


@pytest.fixture
def budget_agent(monkeypatch) -> ErrorBudgetAgent:
    """The Error Budget agent on its heuristics, acting by itself."""
    monkeypatch.setattr(budget_agent_module, "get_provider_for_scope", _no_llm)
    agent = ErrorBudgetAgent()
    agent.status, agent.config = AgentStatus.RUNNING, AgentConfig(policy="auto-approve")
    return agent


async def _slo(*, window_days: int = 30, operation: str | None = OPERATION) -> SloDefinition:
    slo = SloDefinition(
        id=str(uuid.uuid4()), name=f"{SERVICE}-availability-{uuid.uuid4().hex[:6]}", service_name=SERVICE,
        operation_name=operation, slo_type=SloType.AVAILABILITY, target=0.999, window_days=window_days,
    )
    await storage.save_slo(slo)
    return slo


async def _measured(slo: SloDefinition, left: float, burn: float | None, history: timedelta | None, **budget: object) -> None:
    """``slo``'s budget, measured just now: ``left`` of it, burning at ``burn`` over the last hour, over
    ``history`` (None: the whole window)."""
    now = datetime.now(timezone.utc)
    await storage.save_slo_budget(SloBudget(
        slo_id=slo.id, budget_remaining=left, burn_rate=burn, bad=(1 - left) * 100, total=100_000.0, allowed_bad=100.0,
        computed_at=now, covered_from=now - history if history is not None else None,
        **budget,  # type: ignore[arg-type]
    ))


async def _budget_at(left: float, burn: float | None, history: timedelta | None) -> SloDefinition:
    slo = await _slo()
    await _measured(slo, left, burn, history)
    return slo


async def _cycles(agent, n: int = 2) -> None:
    for _ in range(n):
        agent._last_fingerprint_by_tenant.clear()
        await agent.run_cycle()


async def _notices(title: str) -> list[str]:
    return [n.body for n in await storage.list_notifications(limit=None) if n.subject == title]


@pytest.mark.parametrize(("history", "measured"), SPANS)
@pytest.mark.parametrize(("burn", "sentence"), [
    (3.1, "Its budget is down to 4.2% left{measured}, burning at 3.1× over the last hour."),
    (0.0, "Its budget is down to 4.2% left{measured}, with none of it spent in the last hour."),
    (None, "Its budget is down to 4.2% left{measured}, with no requests in the last hour."),
], ids=["burning", "none spent", "no requests"])
async def test_a_freeze_says_what_its_budget_covers(burn, sentence, history, measured, budget_agent, memory_telemetry_store):
    """Freeze asks keep the 24 h start: the label says what the figure covers."""
    await _budget_at(0.042, burn, history)

    await _cycles(budget_agent)

    body = f"{sentence.format(measured=measured)} No deploys until it's back above 15%."
    assert await _notices(FREEZE) == [body]
    assert (await storage.get_active_deploy_freeze(SERVICE)).reason == body


@pytest.mark.parametrize(("history", "measured"), SPANS)
async def test_a_freeze_only_recorded_reads_the_budget_with_what_it_covers(history, measured, budget_agent, memory_telemetry_store):
    budget_agent.config = AgentConfig(policy="record-only")
    await _budget_at(0.042, 3.1, history)

    await _cycles(budget_agent)

    assert await _notices(FREEZE) == []
    rows = (await storage.query_audit_entries(AuditQuery(action_types=("enforce_deployment_freeze",)), limit=5)).entries
    assert [r.description for r in rows] == [f"Its budget is down to 4.2% left{measured}, burning at 3.1× over the last hour."]


@pytest.mark.parametrize(("history", "measured"), SPANS)
@pytest.mark.parametrize(("left", "advice"), [(0.40, "deploy with care"), (0.22, "deploy fixes only")], ids=["yellow", "orange"])
async def test_a_warning_says_what_its_budget_covers(left, advice, history, measured, budget_agent, memory_telemetry_store):
    await _budget_at(left, 0.5, history)

    await _cycles(budget_agent)

    assert await _notices(WARNING) == [f"Its budget is down to {left:.1%} left{measured}: {advice}."]


@pytest.mark.parametrize(("history", "measured"), SPANS)
async def test_a_lift_says_what_its_budget_covers(history, measured, budget_agent, memory_telemetry_store):
    await _budget_at(0.184, 0.5, history)
    await storage.start_deploy_freeze(SERVICE, reason="Enforce deployment freeze", started_by=budget_agent.id)

    await _cycles(budget_agent, 1)

    assert await _notices(LIFT) == [f"Its budget is back to 18.4% left{measured}. Deploys can go ahead."]


async def test_a_warning_about_a_deploy_says_what_its_budget_covers(budget_agent):
    """A deploy's warning rests on the budgets' own zones (service_zones), which carry the span too."""
    analysis = {
        "service_assessments": [], "reallocation_recommendations": [], "active_freezes": [], "forecasts": {}, "trends": {},
        "service_zones": {SERVICE: {"zone": "red", "budget_remaining": 0.03, "budget_span": "1.1 of 30 days"}},
        "deploy_correlations": [{
            "deploy_service": SERVICE, "deploy_version": "1.2.3", "deployed_at": datetime.now(timezone.utc).isoformat(),
            "burn_rate_before": 0.5, "burn_rate_after": 4.0, "burn_rate_change": 3.5, "is_likely_cause": True,
            "correlation_confidence": 0.85,
        }],
        "incident_correlations": [], "overall_summary": "",
    }

    await budget_agent.act_on_decided(await budget_agent.decide(analysis))

    assert await _notices(WARNING) == [
        "Its budget is down to 3.0% left (measured over 1.1 of 30 days): hold deploys. Consider rolling back checkout v1.2.3.",
    ]


async def test_the_budgets_own_zones_carry_the_span(budget_agent, memory_telemetry_store):
    await _budget_at(0.03, 3.1, DAY_AND_A_BIT)

    analysis = await budget_agent.reason(await budget_agent.observe())

    assert analysis["service_zones"][SERVICE]["budget_span"] == "1.1 of 30 days"


# --- what an LLM's reasoning opens with --------------------------------------------------------------


class _Watching:
    """A provider that keeps what the agent shows it, and fails, so the heuristics' answer stands."""

    def __init__(self) -> None:
        self.shown: list[dict] = []

    async def analyze(self, system_prompt, data, question, max_tokens=2048):
        self.shown.append(data)
        raise RuntimeError("no LLM in this test")


@pytest.mark.parametrize(("history", "measured"), SPANS)
@pytest.mark.parametrize(("left", "frozen", "opening"), [
    (0.042, False, "checkout's budget is down to 4.2% left{measured}: hold deploys."),
    (0.35, True, "checkout's budget is back to 35.0% left{measured}: deploy with care."),
], ids=["down", "back"])
async def test_the_opening_an_llm_is_given_says_what_the_budget_covers(
    left, frozen, opening, history, measured, budget_agent, memory_telemetry_store, monkeypatch,
):
    watching = _Watching()
    monkeypatch.setattr(budget_agent_module, "get_provider_for_scope", lambda *_a, **_k: watching)
    await _budget_at(left, 0.5, history)
    if frozen:
        await storage.start_deploy_freeze(SERVICE, reason="Enforce deployment freeze", started_by=budget_agent.id)

    await budget_agent.reason(await budget_agent.observe())

    [shown] = watching.shown
    assert shown["budget_decisions"][SERVICE]["opening"] == opening.format(measured=measured)


@pytest.mark.parametrize(("span", "opening"), [
    ("1.1 of 30 days", "checkout's budget is down to 17.7% left (measured over 1.1 of 30 days): deploy fixes only."),
    ("18 hours of 30 days", "checkout's budget is down to 17.7% left (measured over 18 hours of 30 days): deploy fixes only."),
    (None, "checkout's budget is down to 17.7% left: deploy fixes only."),
])
def test_reasoning_opens_with_the_span(span, opening):
    assert reasoning_opening(SERVICE, 0.177, "orange", frozen=False, lifts=False, span=span) == opening


# --- the agent's own reasoning, with no LLM ----------------------------------------------------------


async def _asking(agent: ErrorBudgetAgent) -> None:
    """``agent`` asks a person before every action."""
    agent.config = AgentConfig(policy="require-approval")
    await storage.save_agent_settings(get_tenant_id(), agent.id, agent.config, "test")


@pytest.mark.parametrize(("history", "measured"), SPANS)
async def test_the_agents_own_why_on_a_freeze_opens_with_its_budget_and_what_it_covers(
    history, measured, registered, memory_telemetry_store,
):
    """With no LLM, the Why a person reads on a freeze opens as an LLM's does: the budget, the span it covers when
    that's less than its window, and the zone's advice. The rest follows as before."""
    await _asking(registered)
    await _budget_at(0.042, 3.1, history)

    await _cycles(registered)

    [request] = await approval_workflow.list_pending()
    assert request.action_type == "enforce_deployment_freeze"
    assert request.reasoning.startswith(
        f"checkout's budget is down to 4.2% left{measured}: hold deploys. Max burn rate: 3.10×. Forecast: ",
    )


@pytest.mark.parametrize(("history", "measured"), SPANS)
@pytest.mark.parametrize(("left", "opening"), [
    (0.184, "checkout's budget is back to 18.4% left{measured}: deploy fixes only."),
    (0.9, "checkout's budget is back to 90.0% left{measured}: safe to deploy."),  # green's advice, as its deploy headline
], ids=["orange", "green"])
async def test_the_agents_own_why_on_a_lift_opens_with_its_budget_back_and_what_it_covers(
    left, opening, history, measured, registered, memory_telemetry_store, monkeypatch,
):
    """Its policies never ask before a lift it makes by itself, but a policy override can: the Why opens as an
    LLM's does, its budget back."""
    monkeypatch.setitem(policy_engine._overrides, "lift_deployment_freeze", PolicyDecision.REQUIRE_APPROVAL)
    await _budget_at(left, 0.5, history)
    await storage.start_deploy_freeze(SERVICE, reason="Enforce deployment freeze", started_by=registered.id)

    await _cycles(registered, 1)

    [request] = await approval_workflow.list_pending()
    assert request.action_type == "lift_deployment_freeze"
    assert request.reasoning.startswith(f"{opening.format(measured=measured)} Max burn rate: 0.50×. Forecast: ")


@pytest.mark.parametrize(("history", "measured"), SPANS)
async def test_the_agents_own_why_on_a_freeze_a_person_holds_reads_its_budget_down_as_its_warning_does(
    history, measured, budget_agent, memory_telemetry_store, monkeypatch,
):
    """A freeze a person started isn't the agent's to lift (held_freezes), so with no LLM its Why reads as its
    warning and an LLM's opening do: the budget down, and a frozen service's advice, never "back to"."""
    await _budget_at(0.184, 0.5, history)
    await storage.start_deploy_freeze(SERVICE, reason="by hand", started_by="sam")
    decided: list = []
    act = budget_agent.act_on_decided

    async def keeping(actions):
        decided.extend(actions)
        return await act(actions)

    monkeypatch.setattr(budget_agent, "act_on_decided", keeping)

    analysis = await budget_agent.reason(await budget_agent.observe())
    await _cycles(budget_agent)

    opening = f"checkout's budget is down to 18.4% left{measured}: hold deploys."
    [assessment] = analysis["service_assessments"]
    assert assessment["can_lift_freeze"] is False
    assert assessment["reasoning"].startswith(f"{opening} Max burn rate: 0.50×. Forecast: ")
    assert await _notices(WARNING) == [f"Its budget is down to 18.4% left{measured}: hold deploys."]
    [warning] = [a for a in decided if a.action_type == "budget_warning"]
    assert warning.params["reasoning"].startswith(opening)
    assert not [a for a in decided if a.action_type == "lift_deployment_freeze"]


# --- the "Its budget reads …% left, but …" family ----------------------------------------------------


@pytest.mark.parametrize(("span", "measured"), [
    ("1.1 of 30 days", " (measured over 1.1 of 30 days)"), ("18 hours of 30 days", " (measured over 18 hours of 30 days)"), (None, ""),
], ids=["1.1 of 30 days", "18 hours of 30 days", "the whole window"])
@pytest.mark.parametrize(("change", "counted", "opens"), [
    (SetChange(stopped=(None,)), {}, "but checkout served no requests"),
    (SetChange(stopped=("GET /a",)), {}, "but GET /a served no requests"),
    (SetChange(stopped=("GET /a", "GET /b")), {}, "but GET /a and GET /b served no requests"),
    (SetChange(to_served=(None,)), {"s": {"set": "served"}}, "but since the freeze its SLOs count only the requests checkout serves"),
    (SetChange(to_served=("GET /a",)), {"s": {"set": "served"}, "t": {"set": "all"}}, "but since the freeze its SLOs for GET /a"),
    (SetChange(to_all=(None,), lookback_days=7), {}, "but checkout hasn't served a request in 7 days"),
    (SetChange(to_all=("GET /a",), lookback_days=7), {}, "but GET /a hasn't served a request in 7 days"),
    (SetChange(to_all=("GET /a", "GET /b"), lookback_days=1), {}, "but GET /a and GET /b haven't served a request in 1 day"),
], ids=["stopped, the service", "stopped", "stopped, several", "served", "served, some", "every span, the service", "every span", "every span, several"])
def test_a_lift_asked_of_a_person_says_what_its_budget_covers(change, counted, opens, span, measured):
    why = ErrorBudgetAgent._lift_ask_words(SERVICE, 35.0, change, counted, span=span)

    assert why is not None and why.startswith(f"Its budget reads 35.0% left{measured}, {opens}")


@pytest.fixture
def registered(budget_agent):
    before = agent_registry.get(budget_agent.id)
    agent_registry.register(budget_agent)
    yield budget_agent
    agent_registry.unregister(budget_agent.id)
    if before is not None:
        agent_registry.register(before)


async def _a_lift_to_ask_about(history: timedelta | None) -> SloDefinition:
    """Frozen while its SLO counted only what checkout served, which now counts every span: at 90% left the
    agent asks a person before it lifts."""
    slo = await _slo(operation=None)
    await _measured(slo, 0.9, 0.5, history, sli_set=SliSet.ALL, entry_lookback_days=7)
    await storage.start_deploy_freeze(SERVICE, reason="r", started_by="error-budget-agent", sli_sets={slo.id: "served"})
    return slo


@pytest.mark.parametrize(("history", "measured"), SPANS)
async def test_the_lift_it_asks_about_says_what_its_budget_covers(history, measured, registered, memory_telemetry_store):
    registered.config = AgentConfig(policy="require-approval")
    await storage.save_agent_settings(get_tenant_id(), registered.id, registered.config, "test")
    await _a_lift_to_ask_about(history)

    await _cycles(registered, 1)

    [request] = await approval_workflow.list_pending()
    assert request.reasoning.startswith(f"Its budget reads 90.0% left{measured}, but checkout hasn't served a request in 7 days")


async def test_an_approved_lift_says_what_the_budget_it_read_again_covers(registered, memory_telemetry_store):
    """Approved, the lift reads the budget again, and its notice gives that budget with the span it covers now."""
    registered.config = AgentConfig(policy="require-approval")
    await storage.save_agent_settings(get_tenant_id(), registered.id, registered.config, "test")
    slo = await _a_lift_to_ask_about(DAY_AND_A_BIT)
    await _cycles(registered, 1)
    [request] = await approval_workflow.list_pending()
    await _measured(slo, 0.8, 0.5, timedelta(hours=60), sli_set=SliSet.ALL, entry_lookback_days=7)  # read again: 2.5 days

    resolved = await approval_workflow.resolve(request.id, ApprovalDecision(approved=True, decided_by="sam"))

    assert resolved.execution_status == "executed", resolved.execution_result
    assert await _notices(LIFT) == ["Its budget is back to 80.0% left (measured over 2.5 of 30 days). Deploys can go ahead."]


async def test_an_approved_lift_read_again_over_its_whole_window_drops_the_span_it_was_asked_with(
    registered, memory_telemetry_store,
):
    """Asked over a day of history, then read again once its budget covers the whole window: the lift's notice
    adds nothing, not the span the ask was decided on."""
    registered.config = AgentConfig(policy="require-approval")
    await storage.save_agent_settings(get_tenant_id(), registered.id, registered.config, "test")
    slo = await _a_lift_to_ask_about(DAY_AND_A_BIT)
    await _cycles(registered, 1)
    [request] = await approval_workflow.list_pending()
    assert request.params["budget_span"] == "1.1 of 30 days"
    await _measured(slo, 0.8, 0.5, None, sli_set=SliSet.ALL, entry_lookback_days=7)  # read again: the whole window

    resolved = await approval_workflow.resolve(request.id, ApprovalDecision(approved=True, decided_by="sam"))

    assert resolved.execution_status == "executed", resolved.execution_result
    assert await _notices(LIFT) == ["Its budget is back to 80.0% left. Deploys can go ahead."]


# --- a service's span is its tightest SLO's ----------------------------------------------------------


def test_a_services_span_is_its_tightest_slos():
    """The figure is the tightest SLO's (least left), so the span is that SLO's own, in its own window: not the
    shortest history of the service's SLOs (covered_from), and not another SLO's window."""
    now = datetime.now(timezone.utc)
    tight = SloDefinition(id="tight", name="t", service_name=SERVICE, operation_name="POST /pay", slo_type=SloType.AVAILABILITY, target=0.999, window_days=7)
    loose = SloDefinition(id="loose", name="l", service_name=SERVICE, operation_name="GET /cart", slo_type=SloType.AVAILABILITY, target=0.99)
    whole = SloDefinition(id="whole", name="w", service_name=SERVICE, operation_name="GET /", slo_type=SloType.AVAILABILITY, target=0.99)
    budgets = {
        "tight": SloBudget(slo_id="tight", budget_remaining=0.042, burn_rate=3.0, computed_at=now, covered_from=now - DAY_AND_A_BIT),
        "loose": SloBudget(slo_id="loose", budget_remaining=0.9, burn_rate=0.1, computed_at=now, covered_from=now - UNDER_A_DAY),
        "whole": SloBudget(slo_id="whole", budget_remaining=0.5, burn_rate=0.1, computed_at=now),
    }

    sb = summarize([loose, whole, tight], budgets)[SERVICE]

    assert (sb.tightest_slo_id, sb.budget_span) == ("tight", "1.1 of 7 days")
    assert sb.covered_from == budgets["loose"].covered_from  # the shortest history, for the agent page's line, as before
    # The tightest over its whole window says nothing, whatever the others' histories
    budgets["whole"] = budgets["whole"].model_copy(update={"budget_remaining": 0.01})
    assert summarize([loose, whole, tight], budgets)[SERVICE].budget_span is None


def test_a_services_span_is_in_its_tightest_slos_window_when_another_slos_is_shorter():
    """The tightest SLO has a 30-day window and another of the service's SLOs a 7-day one: the span is in the
    tightest's window, as its figure is, not in the shortest window of the service."""
    now = datetime.now(timezone.utc)
    tight = SloDefinition(id="tight", name="t", service_name=SERVICE, operation_name="POST /pay", slo_type=SloType.AVAILABILITY, target=0.999)
    week = SloDefinition(id="week", name="w", service_name=SERVICE, operation_name="GET /cart", slo_type=SloType.AVAILABILITY, target=0.99, window_days=7)
    budgets = {
        "tight": SloBudget(slo_id="tight", budget_remaining=0.042, burn_rate=3.0, computed_at=now, covered_from=now - DAY_AND_A_BIT),
        "week": SloBudget(slo_id="week", budget_remaining=0.9, burn_rate=0.1, computed_at=now, covered_from=now - DAY_AND_A_BIT),
    }

    sb = summarize([week, tight], budgets)[SERVICE]

    assert (sb.tightest_slo_id, sb.window_days, sb.budget_span) == ("tight", 30, "1.1 of 30 days")


def test_a_services_span_is_measured_up_to_when_its_budget_was():
    measured_at = datetime(2026, 10, 29, 12, tzinfo=timezone.utc)
    slo = SloDefinition(id="s", name="s", service_name=SERVICE, operation_name=OPERATION, slo_type=SloType.AVAILABILITY, target=0.999)
    budget = SloBudget(slo_id="s", budget_remaining=0.2, burn_rate=1.0, computed_at=measured_at, covered_from=measured_at - timedelta(hours=60))

    assert summarize([slo], {"s": budget})[SERVICE].budget_span == "2.5 of 30 days"


async def test_a_freeze_quotes_the_tightest_slos_span(budget_agent, memory_telemetry_store):
    await _measured(await _slo(), 0.042, 3.1, timedelta(days=7))  # the tightest: a week of history
    await _measured(await _slo(operation="GET /cart"), 0.9, 0.1, DAY_AND_A_BIT)  # the shortest history, with budget to spare

    await _cycles(budget_agent)

    assert await _notices(FREEZE) == [
        "Its budget is down to 4.2% left (measured over 7 of 30 days), burning at 3.1× over the last hour. "
        "No deploys until it's back above 15%.",
    ]
