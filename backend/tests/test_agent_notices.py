"""The built-in agents' notices say what happened and where, then how bad and what to do, in plain words,
and each action's line in the activity on Home and on the service page says the same.

    Error Budget agent ─┬─ asks to record a freeze ▶ Record a deployment freeze on checkout?  (Decisions, the bell)
    │                   ├─ records one ──────────▶ Deployment freeze recorded on checkout
    │                   │                          Its budget is down to 4.2% left, burning at 3.1× over the last hour.
    │                   │                          No deploys until it's back above 15%.
    │                   ├─ lifts one ────────────▶ Deployment freeze lifted on checkout
    │                   │                          Its budget is back to 18.4% left: deploy fixes only.
    │                   └─ warns ────────────────▶ Budget warning on checkout
    │                                              Its budget is down to 40.0% left: deploy with care.
    SLO agent ─┬─ burn-rate alert ───────────────▶ POST /pay on checkout is burning its availability budget
               │                                   Burning at 20× over the last hour, with 0% of its budget left.
               │                                   Severity: critical.
               │  its line in the activity ──────▶ POST /pay availability is burning at 20× over the last hour, …
               ├─ a tighter target would fit ────▶ POST /pay on checkout could hold a tighter availability target
               │                                   Suggested target: 99.7% in place of 99.5%. Its hourly error rate
               │                                   fell to an average of 0.10% over the last 7 days, from 0.50% the
               │                                   7 days before.
               └─ the target may not hold ───────▶ POST /pay on checkout may not hold its availability target
                                                   Suggested target: 98.5% in place of 99%. Its hourly error rate
                                                   rose to an average of … Its target allows 1%.
                  their line in the activity ────▶ Suggested 99.7% in place of 99.5% for POST /pay availability.

A freeze or a lift of the agent's own that didn't happen (only recorded, refused by its policy, or run on a
service already frozen, or no longer frozen) reads its notice's first sentence, the budget it was decided on:
"Its budget is down to 4.2% left, burning at 3.1× over the last hour." Nobody was asked its question. The
rows that were asked keep the question: the agent's asking, and a person's decision.

Each notice here comes from the agent that writes it, run as it runs, and is read back from what was
sent: the inbox's record, and the Slack message for an alert that pages. Each line in the activity is
read back from the audit row the same run wrote, as GET /api/audit serves it to Home and the service page.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import httpx
import pytest

from agenttel_server.agents.capabilities import capability_registry
from agenttel_server.agents.error_budget import agent as budget_agent_module
from agenttel_server.agents.error_budget.agent import ErrorBudgetAgent
from agenttel_server.agents.error_budget.handlers import execute_lift_freeze
from agenttel_server.agents.registry import agent_registry
from agenttel_server.agents.slo.baselines import analyze_baseline_shifts
from agenttel_server.agents.slo.handlers import execute_burn_rate_alert
from agenttel_server.data.storage import storage
from agenttel_server.llm.base import LLMResponse
from agenttel_server.models.agent import AgentAction, AgentConfig, AgentStatus
from agenttel_server.models.approval import ApprovalDecision
from agenttel_server.models.audit import AuditQuery
from agenttel_server.models.capabilities import ToolCallContext
from agenttel_server.models.notification import NotificationChannel
from agenttel_server.models.slo import RemovedSlo, SloBudget, SloDefinition, SloType
from agenttel_server.models.telemetry_store import OperationKey, SliSet
from agenttel_server.platform.approval import approval_workflow
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.dispatchers import slack as slack_module
from agenttel_server.platform.gate_scope import in_the_gate
from agenttel_server.platform.notifications import notification_service
from agenttel_server.platform.policy import PolicyDecision, policy_engine
from agenttel_server.platform.slo.reads import baseline_histories, sli_window
from agenttel_server.platform.slo.windows import format_budget_left, format_burn
from tests.alert_text import figures_of
from tests.sli_traffic import OPERATION, SERVICE, save_slo, seed_operation, write_traffic

FREEZE = "Deployment freeze recorded on checkout"
FREEZE_ASKED = "Record a deployment freeze on checkout?"
LIFT = "Deployment freeze lifted on checkout"
LIFT_ASKED = "Lift the deployment freeze on checkout?"
WARNING = "Budget warning on checkout"
ALERT = "POST /pay on checkout is burning its availability budget"


def _no_llm(*_a, **_k):
    raise RuntimeError("no LLM in this test")


@pytest.fixture
def budget_agent(monkeypatch) -> ErrorBudgetAgent:
    """The Error Budget agent on its heuristics, acting by itself."""
    monkeypatch.setattr(budget_agent_module, "get_provider_for_scope", _no_llm)
    agent = ErrorBudgetAgent()
    agent.status, agent.config = AgentStatus.RUNNING, AgentConfig(policy="auto-approve")
    return agent


async def _budget_at(left: float, burn: float | None, **budget: object) -> SloDefinition:
    """An availability SLO on checkout whose budget reads ``left``, burning at ``burn`` over the last hour
    (None: no requests in it)."""
    slo = SloDefinition(
        id=str(uuid.uuid4()), name=f"{SERVICE}-availability-{OPERATION}", service_name=SERVICE,
        operation_name=OPERATION, slo_type=SloType.AVAILABILITY, target=0.999,
    )
    await storage.save_slo(slo)
    await storage.save_slo_budget(SloBudget(
        slo_id=slo.id, budget_remaining=left, burn_rate=burn, bad=(1 - left) * 100, total=100_000.0, allowed_bad=100.0,
        **budget,  # type: ignore[arg-type]
    ))
    return slo


async def _cycles(agent, n: int = 2) -> None:
    for _ in range(n):
        agent._last_fingerprint_by_tenant.clear()
        await agent.run_cycle()


async def _notices(title: str) -> list[tuple[str, str]]:
    """What the inbox holds under this title, as (title, body)."""
    return [(n.subject, n.body) for n in await storage.list_notifications(limit=None) if n.subject == title]


async def _lines(action_type: str) -> list[str]:
    """The descriptions of the audit rows this action wrote when it ran, newest first: its line in the activity."""
    rows = (await storage.query_audit_entries(AuditQuery(action_types=(action_type,)), limit=20)).entries
    return [row.description for row in rows if row.status == "executed"]


async def _home_and_service_page(client, action_type: str, *, why: bool = False) -> tuple[list[tuple], list[tuple]]:
    """The rows Home's activity and checkout's page read (GET /api/audit, as each asks), for this action:
    (label, description), newest first; ``why``: with the row's outcome detail too, "checkout wasn't frozen"."""
    home = (await client.get("/api/audit?limit=20")).json()["data"]
    page = (await client.get(f"/api/audit?service={SERVICE}&limit=10")).json()["data"]
    return tuple(  # type: ignore[return-value]
        [
            (row["action_label"], row["description"], *((row["outcome_detail"],) if why else ()))
            for row in rows if row["action_type"] == action_type
        ]
        for rows in (home, page)
    )


@pytest.mark.parametrize(("fraction", "shown"), [
    (0.749, "74.9%"), (0.3125, "31.3%"), (1.4, "100.0%"), (0.0, "0%"), (-0.2, "0%"),
], ids=["a figure", "a half rounds up", "never over 100%", "spent", "overspent"])
def test_the_budget_left_reads_as_the_screens_show_it(fraction, shown):
    assert format_budget_left(fraction) == shown


@pytest.mark.parametrize(("rate", "shown"), [
    (0.1734, "0.17×"), (0.5, "0.5×"), (1.0, "1×"), (1.03, "1.03×"), (1.125, "1.13×"), (1.5, "1.5×"), (1.999, "2×"),
    (2.0, "2×"), (2.04, "2×"), (5.0, "5×"), (6.24, "6.2×"), (7.25, "7.3×"), (9.94, "9.9×"), (9.95, "10×"), (12.4, "12×"),
    (0.0, "0×"), (0.003, "<0.01×"),
])
def test_the_burn_reads_as_the_screens_show_it(rate, shown):
    """formatBurn's figure: fewer decimals as it grows, no trailing zeros, a half rounding up, "0×" for
    none and "<0.01×" under 0.005."""
    assert format_burn(rate) == shown


@pytest.mark.parametrize(("hours", "said"), [(1, "hour"), (6, "6 hours"), (24, "24 hours"), (72, "72 hours"), (1.5, "1.5 hours")])
def test_a_window_reads_as_over_the_last(hours, said):
    from agenttel_server.platform.slo import windows

    assert windows.format_window(hours) == said


# --- the Error Budget agent records a freeze ---------------------------------------------------------


async def test_a_freeze_the_agent_records_says_its_budget_its_burn_over_the_hour_and_when_it_lifts(budget_agent, memory_telemetry_store):
    await _budget_at(0.042, 3.1)

    await _cycles(budget_agent)

    body = "Its budget is down to 4.2% left, burning at 3.1× over the last hour. No deploys until it's back above 15%."
    assert await _notices(FREEZE) == [(FREEZE, body)]
    assert await _lines("enforce_deployment_freeze") == [body]  # recorded under auto-approve
    assert (await storage.get_active_deploy_freeze(SERVICE)).reason == body


async def test_a_freeze_on_an_hour_that_spent_none_of_its_budget_says_so(budget_agent, memory_telemetry_store):
    """The last hour had requests, and none failed: not "burning at 0×"."""
    await _budget_at(0.042, 0.0)

    await _cycles(budget_agent)

    body = "Its budget is down to 4.2% left, with none of it spent in the last hour. No deploys until it's back above 15%."
    assert await _notices(FREEZE) == [(FREEZE, body)]
    assert await _lines("enforce_deployment_freeze") == [body]


async def test_a_freeze_on_an_hour_without_requests_says_so(budget_agent, memory_telemetry_store):
    await _budget_at(0.042, None)

    await _cycles(budget_agent)

    body = "Its budget is down to 4.2% left, with no requests in the last hour. No deploys until it's back above 15%."
    assert await _notices(FREEZE) == [(FREEZE, body)]
    assert await _lines("enforce_deployment_freeze") == [body]


async def test_a_spent_budget_reads_0_percent(budget_agent, memory_telemetry_store):
    await _budget_at(0.0, 12.0)

    await _cycles(budget_agent)

    assert await _notices(FREEZE) == [
        (FREEZE, "Its budget is down to 0% left, burning at 12× over the last hour. No deploys until it's back above 15%."),
    ]


@pytest.mark.parametrize(("burn", "shown"), [(5.0, "5×"), (1.5, "1.5×"), (0.003, "<0.01×")])
async def test_a_freezes_burn_reads_as_the_screens_show_it(burn, shown, budget_agent, memory_telemetry_store):
    await _budget_at(0.042, burn)

    await _cycles(budget_agent)

    assert await _notices(FREEZE) == [
        (FREEZE, f"Its budget is down to 4.2% left, burning at {shown} over the last hour. No deploys until it's back above 15%."),
    ]


@pytest.mark.parametrize(("params", "line"), [
    ({"freeze_lift_threshold": 0.3}, "30%"),  # the agent's own lift threshold
    ({"zone_orange_threshold": 0.2}, "25%"),  # its red line moved, the margin with it
    ({"freeze_lift_threshold": 0.125}, "13%"),  # to a whole percent, a half rounding up, as the agent's page shows it
], ids=["lift threshold", "red line", "a lift threshold between whole percents"])
async def test_the_line_it_lifts_over_is_the_agents_own(params, line, budget_agent, memory_telemetry_store):
    budget_agent.config = AgentConfig(policy="auto-approve", params=params)
    await _budget_at(0.042, 3.1)

    await _cycles(budget_agent)

    [(_, body)] = await _notices(FREEZE)
    assert body.endswith(f"No deploys until it's back above {line}.")


@pytest.mark.parametrize(("orange", "line"), [(0.2, "20%"), (0.225, "23%")], ids=["a whole percent", "between whole percents"])
async def test_a_service_with_a_higher_red_line_of_its_own_lifts_over_that(orange, line, budget_agent, memory_telemetry_store):
    await budget_agent.memory.set(f"zone_thresholds_{SERVICE}", {"green": 0.6, "yellow": 0.4, "orange": orange})
    await _budget_at(0.18, 3.1)  # red on its own lines, orange on the agent's

    await _cycles(budget_agent)

    assert await _notices(FREEZE) == [
        (FREEZE, f"Its budget is down to 18.0% left, burning at 3.1× over the last hour. No deploys until it's back above {line}."),
    ]


# --- ... asks before it records one, the default policy ----------------------------------------------


@pytest.fixture
def registered(budget_agent):
    """The agent registered, as at startup, so a person's approval runs through it."""
    before = agent_registry.get(budget_agent.id)
    agent_registry.register(budget_agent)
    yield budget_agent
    agent_registry.unregister(budget_agent.id)
    if before is not None:
        agent_registry.register(before)


async def _asks_first(agent: ErrorBudgetAgent) -> None:
    """The agent's policy is the default: it asks before it records a freeze."""
    agent.config = AgentConfig(policy="require-approval")
    await storage.save_agent_settings(get_tenant_id(), agent.id, agent.config, "test")


async def test_a_freeze_request_asks_a_question_on_its_card_and_in_the_bell(client, registered, memory_telemetry_store):
    await _asks_first(registered)
    await _budget_at(0.042, 3.1)

    await _cycles(registered)

    [card] = (await client.get("/api/approvals")).json()["data"]
    assert (card["action_type"], card["description"]) == ("enforce_deployment_freeze", FREEZE_ASKED)
    assert [(n.subject, n.body) for n in await storage.list_notifications(limit=None) if n.recipient == "approvers"] == [
        (FREEZE_ASKED, "The Error Budget agent is asking for your approval. Risk: high."),
    ]
    # The row saying it asked reads the question, as a lift the agent asks about does
    assert await _home_and_service_page(client, "enforce_deployment_freeze") == (
        [("Asked to record a freeze", FREEZE_ASKED)], [("Asked to record a freeze", FREEZE_ASKED)],
    )
    assert await storage.get_active_deploy_freeze(SERVICE) is None


async def test_a_freeze_a_person_approved_reads_its_notice_on_home_and_the_service_page(client, registered, memory_telemetry_store):
    await _asks_first(registered)
    await _budget_at(0.042, 3.1)
    await _cycles(registered)
    [request] = await approval_workflow.list_pending()

    resolved = await approval_workflow.resolve(request.id, ApprovalDecision(approved=True, decided_by="sam"))

    assert resolved.execution_status == "executed", resolved.execution_result
    body = "Its budget is down to 4.2% left, burning at 3.1× over the last hour. No deploys until it's back above 15%."
    assert await _notices(FREEZE) == [(FREEZE, body)]
    home, page = await _home_and_service_page(client, "enforce_deployment_freeze")
    assert sorted(home) == sorted(page) == sorted([
        ("Approved a request to record a freeze", f"Approved by sam: {FREEZE_ASKED}"),  # sam's own row
        ("Recorded a freeze", body),
        ("Asked to record a freeze", FREEZE_ASKED),
    ])
    assert (await storage.get_active_deploy_freeze(SERVICE)).reason == body


async def test_a_freeze_auto_approved_reads_its_notice_on_home_and_the_service_page(client, registered, memory_telemetry_store):
    await _budget_at(0.042, 3.1)

    await _cycles(registered)

    body = "Its budget is down to 4.2% left, burning at 3.1× over the last hour. No deploys until it's back above 15%."
    assert await _home_and_service_page(client, "enforce_deployment_freeze") == (
        [("Recorded a freeze", body)], [("Recorded a freeze", body)],
    )


@pytest.fixture
def with_tools(registered):
    """Its tools registered too, as at startup, so chat and /mcp can ask it for a freeze."""
    before = capability_registry.get_tools(agent_id=registered.id)
    capability_registry.register_tools(registered.id, registered.register_capabilities())
    yield registered
    capability_registry.unregister_tools(registered.id)
    if before:
        capability_registry.register_tools(registered.id, before)


# A freeze asked for through a tool: the tool's title, its card in Decisions and its row in the activity
TOOL_FREEZE = "Enforce deploy freeze on checkout: Release train"


async def _freeze_through_the_tool(agent: ErrorBudgetAgent) -> None:
    asked = await capability_registry.call_tool(
        agent.id, "enforce_deploy_freeze", {"service": SERVICE, "reason": "Release train"},
        ToolCallContext(tenant_id=get_tenant_id(), caller_agent_id="chat"),
    )
    assert asked.success, asked.error


async def test_a_freeze_asked_for_through_a_tool_reads_the_reason_given(client, with_tools, memory_telemetry_store):
    """Its notice names no budget it never read: the reason whoever asked gave. Its row keeps the asker's
    words, as its card in Decisions does."""
    await _asks_first(with_tools)
    await _freeze_through_the_tool(with_tools)
    [request] = await approval_workflow.list_pending()

    resolved = await approval_workflow.resolve(request.id, ApprovalDecision(approved=True, decided_by="sam"))

    assert resolved.execution_status == "executed", resolved.execution_result
    assert await _notices(FREEZE) == [(FREEZE, "Reason given: Release train")]
    for rows in await _home_and_service_page(client, "enforce_deployment_freeze"):
        assert [row for row in rows if row[0] == "Recorded a freeze"] == [("Recorded a freeze", TOOL_FREEZE)]
    # The freeze keeps the asker's words as its reason
    assert (await storage.get_active_deploy_freeze(SERVICE)).reason == TOOL_FREEZE


async def test_a_freeze_asked_for_through_a_tool_reads_the_same_when_its_policy_runs_it(client, with_tools, memory_telemetry_store):
    """Under auto-approve the action gate runs it, with the asker's words: its row reads as when a person
    approved it."""
    with_tools.config = AgentConfig(policy="auto-approve")
    await storage.save_agent_settings(get_tenant_id(), with_tools.id, with_tools.config, "test")

    await _freeze_through_the_tool(with_tools)

    assert await storage.get_active_deploy_freeze(SERVICE) is not None
    assert await _home_and_service_page(client, "enforce_deployment_freeze") == (
        [("Recorded a freeze", TOOL_FREEZE)], [("Recorded a freeze", TOOL_FREEZE)],
    )


async def test_a_freeze_request_a_person_rejected_keeps_the_question(client, registered, memory_telemetry_store):
    """The rows that were asked: the agent's asking, and sam's rejection."""
    await _asks_first(registered)
    await _budget_at(0.042, 3.1)
    await _cycles(registered)
    [request] = await approval_workflow.list_pending()

    await approval_workflow.resolve(request.id, ApprovalDecision(approved=False, decided_by="sam"))

    home, page = await _home_and_service_page(client, "enforce_deployment_freeze", why=True)
    assert sorted(home) == sorted(page) == sorted([
        ("Asked to record a freeze", FREEZE_ASKED, "Waiting for approval"),
        ("Rejected a request to record a freeze", f"Rejected by sam: {FREEZE_ASKED}", "Rejected by sam"),
    ])
    assert await _notices(FREEZE) == []


# --- ... and one that didn't happen: its row reads the budget it was decided on, its notice's first sentence --


# Each way its notice reads the last hour (burn None: no requests in it)
DECIDED_ON = pytest.mark.parametrize(("burn", "budget"), [
    (3.1, "Its budget is down to 4.2% left, burning at 3.1× over the last hour."),
    (0.0, "Its budget is down to 4.2% left, with none of it spent in the last hour."),
    (None, "Its budget is down to 4.2% left, with no requests in the last hour."),
], ids=["burning", "none spent", "no requests"])


@DECIDED_ON
async def test_a_freeze_only_recorded_reads_the_budget_it_was_decided_on(burn, budget, client, budget_agent, memory_telemetry_store):
    """Under record-only nothing is frozen and nobody is asked: not the question it's decided with, which
    drops why, nor the notice's second sentence, the hold that wasn't recorded."""
    budget_agent.config = AgentConfig(policy="record-only")
    await _budget_at(0.042, burn)

    await _cycles(budget_agent)

    assert await storage.get_active_deploy_freeze(SERVICE) is None
    assert await _home_and_service_page(client, "enforce_deployment_freeze") == (
        [("Would have recorded a freeze", budget)], [("Would have recorded a freeze", budget)],
    )
    assert await _notices(FREEZE) == []


@DECIDED_ON
async def test_a_freeze_its_policy_refused_reads_the_budget_it_was_decided_on(burn, budget, client, budget_agent, memory_telemetry_store, monkeypatch):
    monkeypatch.setitem(policy_engine._overrides, "enforce_deployment_freeze", PolicyDecision.DENY)
    await _budget_at(0.042, burn)

    await _cycles(budget_agent)

    assert await storage.get_active_deploy_freeze(SERVICE) is None
    assert await _home_and_service_page(client, "enforce_deployment_freeze", why=True) == (
        [("Tried to record a freeze", budget, "Denied by policy")], [("Tried to record a freeze", budget, "Denied by policy")],
    )
    assert await _notices(FREEZE) == []


@DECIDED_ON
async def test_a_freeze_approved_once_checkout_was_frozen_reads_the_budget_it_was_decided_on(burn, budget, client, registered, memory_telemetry_store):
    """priya froze checkout by hand before sam approved: nothing is recorded, and the agent's row says why. The
    rows that were asked keep the question."""
    await _asks_first(registered)
    await _budget_at(0.042, burn)
    await _cycles(registered)
    [request] = await approval_workflow.list_pending()
    await storage.start_deploy_freeze(SERVICE, reason="Manual freeze", started_by="priya")

    resolved = await approval_workflow.resolve(request.id, ApprovalDecision(approved=True, decided_by="sam"))

    assert (resolved.execution_status, resolved.execution_result) == ("failed", f"{SERVICE} was already frozen")
    home, page = await _home_and_service_page(client, "enforce_deployment_freeze", why=True)
    assert sorted(home) == sorted(page) == sorted([
        ("Asked to record a freeze", FREEZE_ASKED, "Waiting for approval"),
        ("Tried to record a freeze", budget, f"{SERVICE} was already frozen"),
        ("Approved a request to record a freeze", f"Approved by sam: {FREEZE_ASKED}", None),
    ])
    assert (await storage.get_active_deploy_freeze(SERVICE)).reason == "Manual freeze"
    assert await _notices(FREEZE) == []


@pytest.mark.parametrize("outcome", ["only recorded", "approved once checkout was frozen"])
async def test_a_freeze_asked_for_through_a_tool_that_didnt_happen_keeps_the_askers_words(outcome, client, with_tools, memory_telemetry_store):
    """It read no budget: its rows keep the asker's words, as its card does."""
    if outcome == "only recorded":
        with_tools.config = AgentConfig(policy="record-only")
        await storage.save_agent_settings(get_tenant_id(), with_tools.id, with_tools.config, "test")
    else:
        await _asks_first(with_tools)
    await _freeze_through_the_tool(with_tools)
    if outcome != "only recorded":
        [request] = await approval_workflow.list_pending()
        await storage.start_deploy_freeze(SERVICE, reason="Manual freeze", started_by="priya")
        await approval_workflow.resolve(request.id, ApprovalDecision(approved=True, decided_by="sam"))

    home, page = await _home_and_service_page(client, "enforce_deployment_freeze", why=True)
    assert sorted(home) == sorted(page) == sorted(
        [("Would have recorded a freeze", TOOL_FREEZE, None)] if outcome == "only recorded" else [
            ("Tried to record a freeze", TOOL_FREEZE, f"{SERVICE} was already frozen"),
            ("Approved a request to record a freeze", f"Approved by sam: {TOOL_FREEZE}", None),
        ],
    )


# --- ... and lifts one -------------------------------------------------------------------------------


async def test_a_freeze_the_agent_lifts_says_the_budget_it_recovered_to(client, budget_agent, memory_telemetry_store):
    await _budget_at(0.184, 0.5)
    await storage.start_deploy_freeze(SERVICE, reason="Enforce deployment freeze", started_by=budget_agent.id)

    await _cycles(budget_agent, 1)

    assert await storage.get_active_deploy_freeze(SERVICE) is None
    body = "Its budget is back to 18.4% left: deploy fixes only."
    assert await _notices(LIFT) == [(LIFT, body)]
    assert await _home_and_service_page(client, "lift_deployment_freeze") == ([("Lifted a freeze", body)], [("Lifted a freeze", body)])


# The budget the agent's own lift is decided on, its notice's first sentence: a lift that didn't happen reads it
LIFT_DECIDED_ON = "Its budget is back to 18.4% left."
# Why a lift lifted nothing once the freeze it was decided or asked about had ended
FREEZE_ENDED = budget_agent_module.LIFT_ASK_FREEZE_ENDED.format(service=SERVICE)


async def test_a_lift_only_recorded_reads_the_budget_it_was_decided_on(client, budget_agent, memory_telemetry_store):
    """Under record-only the freeze stays on and the deploy check still blocks: its row reads the budget, as a
    freeze only recorded does, never that deploys can go ahead."""
    budget_agent.config = AgentConfig(policy="record-only")
    await _budget_at(0.184, 0.5)
    await storage.start_deploy_freeze(SERVICE, reason="Enforce deployment freeze", started_by=budget_agent.id)

    await _cycles(budget_agent, 1)

    assert await storage.get_active_deploy_freeze(SERVICE) is not None
    assert await _home_and_service_page(client, "lift_deployment_freeze") == (
        [("Would have lifted a freeze", LIFT_DECIDED_ON)], [("Would have lifted a freeze", LIFT_DECIDED_ON)],
    )
    assert await _notices(LIFT) == []


async def test_a_lift_its_policy_refused_reads_the_budget_it_was_decided_on(client, budget_agent, memory_telemetry_store, monkeypatch):
    monkeypatch.setitem(policy_engine._overrides, "lift_deployment_freeze", PolicyDecision.DENY)
    await _budget_at(0.184, 0.5)
    await storage.start_deploy_freeze(SERVICE, reason="Enforce deployment freeze", started_by=budget_agent.id)

    await _cycles(budget_agent, 1)

    assert await storage.get_active_deploy_freeze(SERVICE) is not None
    assert await _home_and_service_page(client, "lift_deployment_freeze", why=True) == (
        [("Tried to lift a freeze", LIFT_DECIDED_ON, "Denied by policy")],
        [("Tried to lift a freeze", LIFT_DECIDED_ON, "Denied by policy")],
    )
    assert await _notices(LIFT) == []


async def test_a_lift_that_found_no_freeze_reads_the_budget_and_why(client, budget_agent, memory_telemetry_store):
    """The freeze ended between the agent's decision and its run: nothing lifted, so its row gives the budget it
    was decided on and why it lifted nothing, the freeze it decided to lift having ended, never that deploys can go
    ahead."""
    await _budget_at(0.184, 0.5)
    freeze, _ = await storage.start_deploy_freeze(SERVICE, reason="Enforce deployment freeze", started_by=budget_agent.id)
    lift = await budget_agent._lift(freeze, {}, {"service": SERVICE, "zone": "orange", "budget_remaining": 0.184, "burn_rate": 0.5}, {})
    await storage.lift_deploy_freeze(SERVICE, lifted_by="sam")

    await budget_agent.act_on_decided([lift])

    rows = (await client.get(f"/api/audit?service={SERVICE}&limit=10")).json()["data"]
    assert [(row["action_label"], row["description"], row["outcome_detail"]) for row in rows] == [
        ("Tried to lift a freeze", LIFT_DECIDED_ON, FREEZE_ENDED),
    ]
    assert await _notices(LIFT) == []


async def test_a_lift_it_makes_by_itself_approved_once_the_freeze_ended_reads_the_budget_and_why(client, registered, memory_telemetry_store, monkeypatch):
    """Its policies never ask before a lift it makes by itself, but a policy override can. Approved once the
    freeze had ended, it lifts nothing: its row reads the budget it was decided on and why, and the rows that
    asked keep the question."""
    monkeypatch.setitem(policy_engine._overrides, "lift_deployment_freeze", PolicyDecision.REQUIRE_APPROVAL)
    await _budget_at(0.184, 0.5)
    await storage.start_deploy_freeze(SERVICE, reason="Enforce deployment freeze", started_by=registered.id)
    await _cycles(registered, 1)
    [request] = await approval_workflow.list_pending()
    await storage.lift_deploy_freeze(SERVICE, lifted_by="priya")

    resolved = await approval_workflow.resolve(request.id, ApprovalDecision(approved=True, decided_by="sam"))

    assert (resolved.execution_status, resolved.execution_result) == ("failed", FREEZE_ENDED)
    home, page = await _home_and_service_page(client, "lift_deployment_freeze", why=True)
    assert sorted(home) == sorted(page) == sorted([
        ("Asked to lift a freeze", LIFT_ASKED, "Waiting for approval"),
        ("Tried to lift a freeze", LIFT_DECIDED_ON, FREEZE_ENDED),
        ("Approved a request to lift a freeze", f"Approved by sam: {LIFT_ASKED}", None),
    ])
    assert await _notices(LIFT) == []


async def _a_lift_to_ask_about() -> SloDefinition:
    """Frozen while its SLO counted only what checkout served, which now counts every span: at 90% left the
    agent asks a person before it lifts (lift_deploy_freeze)."""
    slo = SloDefinition(
        id=str(uuid.uuid4()), name=f"{SERVICE} availability", service_name=SERVICE, slo_type=SloType.AVAILABILITY, target=0.999,
    )
    await storage.save_slo(slo)
    await _left_counting_every_span(slo, 0.9)
    await storage.start_deploy_freeze(SERVICE, reason="r", started_by="error-budget-agent", sli_sets={slo.id: "served"})
    return slo


async def _left_counting_every_span(slo: SloDefinition, left: float) -> None:
    await storage.save_slo_budget(SloBudget(
        slo_id=slo.id, budget_remaining=left, burn_rate=0.5, bad=(1 - left) * 100, total=100_000.0, allowed_bad=100.0,
        sli_set=SliSet.ALL, entry_lookback_days=7,
    ))


LIFT_ASKING = ("Asked to lift a freeze", LIFT_ASKED, "Waiting for approval")
LIFT_APPROVED = ("Approved a request to lift a freeze", f"Approved by sam: {LIFT_ASKED}", None)


@pytest.mark.parametrize(("outcome", "rows"), [
    ("approved", [
        LIFT_ASKING, ("Lifted a freeze", f"Lifted the deployment freeze on {SERVICE}: approved by sam.", None), LIFT_APPROVED,
    ]),
    ("approved once the freeze ended", [
        LIFT_ASKING, ("Tried to lift a freeze", LIFT_ASKED, f"Nothing lifted: the freeze on {SERVICE} had already ended."),
        LIFT_APPROVED,
    ]),
    ("approved once the budget fell back", [
        LIFT_ASKING, ("Tried to lift a freeze", LIFT_ASKED, f"Nothing lifted: {SERVICE}'s budget fell back to 15% or less."),
        LIFT_APPROVED,
    ]),
    ("rejected", [LIFT_ASKING, ("Rejected a request to lift a freeze", f"Rejected by sam: {LIFT_ASKED}", "Rejected by sam")]),
    ("only recorded", [("Would have lifted a freeze", LIFT_ASKED, None)]),
    ("refused by its policy", [("Tried to lift a freeze", LIFT_ASKED, "Denied by policy")]),
])
async def test_a_lift_it_asks_a_person_about_keeps_its_words(outcome, rows, client, registered, memory_telemetry_store, monkeypatch):
    """Its question on every row but the lift's own, which names who approved it."""
    if outcome == "only recorded":
        registered.config = AgentConfig(policy="record-only")
    else:
        await _asks_first(registered)
    if outcome == "refused by its policy":
        monkeypatch.setitem(policy_engine._overrides, "lift_deploy_freeze", PolicyDecision.DENY)
    slo = await _a_lift_to_ask_about()
    await _cycles(registered, 1)
    if outcome == "approved once the freeze ended":
        await storage.lift_deploy_freeze(SERVICE, lifted_by="priya")
    if outcome == "approved once the budget fell back":
        await _left_counting_every_span(slo, 0.12)
    if outcome.startswith("approved") or outcome == "rejected":
        [request] = await approval_workflow.list_pending()
        await approval_workflow.resolve(request.id, ApprovalDecision(approved=outcome != "rejected", decided_by="sam"))

    home, page = await _home_and_service_page(client, "lift_deploy_freeze", why=True)
    assert sorted(home) == sorted(page) == sorted(rows)


async def test_a_lift_it_asks_about_keeps_its_words_when_it_finds_no_freeze(client, budget_agent, memory_telemetry_store):
    """Only a lift it makes by itself reads the budget it was decided on when it finds no freeze to lift. The
    lift it asks a person about carries a budget too, but keeps its words."""
    lift = AgentAction(
        id=str(uuid.uuid4()), agent_id=budget_agent.id, action_type="lift_deploy_freeze", description=LIFT_ASKED,
        params={"service": SERVICE, "freeze_id": str(uuid.uuid4()), "budget_remaining": 0.9}, tenant_id=get_tenant_id(),
    )

    with in_the_gate(budget_agent.id):
        done = await execute_lift_freeze(budget_agent.id, lift)

    assert (done.status, done.result) == ("failed", f"{SERVICE} wasn't frozen")
    assert await _home_and_service_page(client, "lift_deploy_freeze", why=True) == (
        [("Tried to lift a freeze", LIFT_ASKED, f"{SERVICE} wasn't frozen")],
        [("Tried to lift a freeze", LIFT_ASKED, f"{SERVICE} wasn't frozen")],
    )


# --- ... and a freeze or lift that didn't happen in a way with no words of its own yet: its row keeps the question --


RUN_FAILED = "The action failed"
SLO_REMOVED = (
    f"An SLO on {SERVICE} was removed after this was asked, so the budget it rests on no longer stands: no freeze was recorded"
)
FREEZE_ASKING = ("Asked to record a freeze", FREEZE_ASKED, "Waiting for approval")
FREEZE_APPROVED = ("Approved a request to record a freeze", f"Approved by sam: {FREEZE_ASKED}", None)


def _an_slo_removed_once_it_asked(monkeypatch) -> None:
    """An SLO on checkout removed after the freeze request was made, as a person approved it."""
    listed = storage.list_removed_slos

    async def with_one_removed() -> list[RemovedSlo]:
        gone = SloDefinition(id=str(uuid.uuid4()), name="gone", service_name=SERVICE, slo_type=SloType.AVAILABILITY, target=0.99)
        return [*await listed(), RemovedSlo(**gone.model_dump(), removed_at=datetime.now(timezone.utc), removed_by="priya")]

    monkeypatch.setattr(storage, "list_removed_slos", with_one_removed)


@pytest.mark.parametrize(("outcome", "action_type", "rows"), [
    ("a freeze it records by itself, whose run raised", "enforce_deployment_freeze", [
        ("Tried to record a freeze", FREEZE_ASKED, RUN_FAILED),
    ]),
    ("a lift it makes by itself, whose run raised", "lift_deployment_freeze", [("Tried to lift a freeze", LIFT_ASKED, RUN_FAILED)]),
    ("a freeze approved, whose run raised", "enforce_deployment_freeze", [
        FREEZE_ASKING, ("Tried to record a freeze", FREEZE_ASKED, RUN_FAILED), FREEZE_APPROVED,
    ]),
    ("a freeze approved once an SLO on checkout was removed", "enforce_deployment_freeze", [
        FREEZE_ASKING, ("Tried to record a freeze", FREEZE_ASKED, SLO_REMOVED), FREEZE_APPROVED,
    ]),
])
async def test_a_freeze_or_lift_whose_run_raised_or_lost_its_budget_keeps_the_question(
    outcome, action_type, rows, client, registered, memory_telemetry_store, monkeypatch,
):
    """Neither happened, but these rows have no words of their own yet: they read the question the action was
    decided with, whether or not anyone was asked it."""
    raised = AsyncMock(side_effect=RuntimeError("disk full"))
    if "approved" in outcome:
        await _asks_first(registered)
    if "lift" in outcome:
        await _budget_at(0.184, 0.5)
        await storage.start_deploy_freeze(SERVICE, reason="Enforce deployment freeze", started_by=registered.id)
        monkeypatch.setattr(storage, "lift_deploy_freeze", raised)
        await _cycles(registered, 1)
    else:
        await _budget_at(0.042, 3.1)
        if "by itself" in outcome:
            monkeypatch.setattr(storage, "start_deploy_freeze", raised)
        await _cycles(registered)
    if "approved" in outcome:
        [request] = await approval_workflow.list_pending()
        if "raised" in outcome:
            monkeypatch.setattr(storage, "start_deploy_freeze", raised)
        else:
            _an_slo_removed_once_it_asked(monkeypatch)
        resolved = await approval_workflow.resolve(request.id, ApprovalDecision(approved=True, decided_by="sam"))
        assert resolved.execution_status == "failed", resolved.execution_result

    home, page = await _home_and_service_page(client, action_type, why=True)
    assert sorted(home) == sorted(page) == sorted(rows)
    assert await _notices(FREEZE) == await _notices(LIFT) == []


async def test_an_override_a_person_approved_reads_no_budget_it_didnt_read(client, registered, memory_telemetry_store):
    await storage.start_deploy_freeze(SERVICE, reason="Enforce deployment freeze", started_by=registered.id)
    assert (await client.post(f"/api/error-budget/services/{SERVICE}/override")).status_code == 200
    [request] = await approval_workflow.list_pending()

    resolved = await approval_workflow.resolve(request.id, ApprovalDecision(approved=True, decided_by="sam"))

    assert resolved.execution_status == "executed", resolved.execution_result
    assert await _notices(LIFT) == [(LIFT, "Deploys can go ahead.")]  # as before: words kept, no budget named
    assert await _lines("lift_deployment_freeze") == [f"Override freeze for {SERVICE}"]  # the run of a person's ask keeps its words


@pytest.mark.parametrize(("outcome", "row"), [
    ("only recorded", ("Would have overridden a freeze", f"Override freeze for {SERVICE}", None)),
    ("refused by its policy", ("Tried to override a freeze", f"Override freeze for {SERVICE}", "Denied by policy")),
])
async def test_an_override_that_didnt_happen_keeps_its_words(outcome, row, client, registered, memory_telemetry_store, monkeypatch):
    """A person's ask, which read no budget: only recorded or refused by its policy, its row keeps its words."""
    if outcome == "only recorded":
        registered.config = AgentConfig(policy="record-only")
        await storage.save_agent_settings(get_tenant_id(), registered.id, registered.config, "test")
    else:
        monkeypatch.setitem(policy_engine._overrides, "override_deployment_freeze", PolicyDecision.DENY)
    await storage.start_deploy_freeze(SERVICE, reason="Enforce deployment freeze", started_by=registered.id)

    assert (await client.post(f"/api/error-budget/services/{SERVICE}/override")).status_code == 200

    assert await storage.get_active_deploy_freeze(SERVICE) is not None
    assert await _home_and_service_page(client, "override_deployment_freeze", why=True) == ([row], [row])


# --- ... and warns -----------------------------------------------------------------------------------


@pytest.mark.parametrize(("left", "body"), [
    (0.40, "Its budget is down to 40.0% left: deploy with care."),  # between the yellow and green lines
    (0.22, "Its budget is down to 22.0% left: deploy fixes only."),  # between the orange and yellow lines
], ids=["yellow", "orange"])
async def test_a_warning_gives_the_deploy_advice_of_the_agents_page(left, body, client, budget_agent, memory_telemetry_store):
    await _budget_at(left, 0.5)

    await _cycles(budget_agent)

    assert await _notices(WARNING) == [(WARNING, body)]
    assert await _home_and_service_page(client, "budget_warning") == (
        [("Raised a budget warning", body)], [("Raised a budget warning", body)],
    )


async def test_a_warning_reads_the_services_own_lines(budget_agent, memory_telemetry_store):
    await budget_agent.memory.set(f"zone_thresholds_{SERVICE}", {"green": 0.6, "yellow": 0.45, "orange": 0.2})
    await _budget_at(0.40, 0.5)  # with care on the agent's lines, fixes only on its own

    await _cycles(budget_agent)

    assert await _notices(WARNING) == [(WARNING, "Its budget is down to 40.0% left: deploy fixes only.")]
    assert await _lines("budget_warning") == ["Its budget is down to 40.0% left: deploy fixes only."]


async def test_a_frozen_service_is_warned_to_hold_deploys(budget_agent, memory_telemetry_store):
    """Under the lift line and frozen: the agent's page reads a frozen service as red, and says to hold deploys."""
    await _budget_at(0.12, 0.5)
    await storage.start_deploy_freeze(SERVICE, reason="Enforce deployment freeze", started_by=budget_agent.id)

    await _cycles(budget_agent)

    body = "Its budget is down to 12.0% left: hold deploys."
    assert await _notices(WARNING) == [(WARNING, body)]
    assert await _lines("budget_warning") == [body]


async def test_a_service_frozen_between_its_warning_and_the_run_is_warned_to_hold_deploys(client, budget_agent, memory_telemetry_store, monkeypatch):
    """Decided on a service not yet frozen, the warning reads "deploy fixes only". Frozen before it runs, its
    notice says to hold deploys, and its row says the same."""
    await _budget_at(0.22, 0.5)
    decide, decided = budget_agent.decide, []

    async def then_frozen(analysis):
        actions = await decide(analysis)
        decided.extend(action.description for action in actions if action.action_type == "budget_warning")
        if decided:
            await storage.start_deploy_freeze(SERVICE, reason="Release train", started_by="sam")
        return actions

    monkeypatch.setattr(budget_agent, "decide", then_frozen)

    await _cycles(budget_agent)

    assert decided == ["Its budget is down to 22.0% left: deploy fixes only."]
    body = "Its budget is down to 22.0% left: hold deploys."
    assert await _notices(WARNING) == [(WARNING, body)]
    assert await _home_and_service_page(client, "budget_warning") == (
        [("Raised a budget warning", body)], [("Raised a budget warning", body)],
    )


@pytest.mark.parametrize(("left", "frozen", "body"), [
    (0.22, False, "Its budget is down to 22.0% left: deploy fixes only."),
    (0.12, True, "Its budget is down to 12.0% left: hold deploys."),
], ids=["orange", "frozen"])
async def test_a_warning_only_recorded_reads_the_notice_it_would_have_sent(left, frozen, body, client, budget_agent, memory_telemetry_store):
    """Under record-only nothing is sent: its row reads the words it was decided with."""
    budget_agent.config = AgentConfig(policy="record-only")
    await _budget_at(left, 0.5)
    if frozen:
        await storage.start_deploy_freeze(SERVICE, reason="Enforce deployment freeze", started_by=budget_agent.id)

    await _cycles(budget_agent)

    assert await _home_and_service_page(client, "budget_warning") == (
        [("Would have raised a budget warning", body)], [("Would have raised a budget warning", body)],
    )
    assert await _notices(WARNING) == []


async def test_the_agents_own_forecast_isnt_a_recommendation(budget_agent, memory_telemetry_store):
    """Its heuristics recommend the zone's policy, and a critical forecast naming the SLO by its stored name:
    the deploy advice says what that policy does. The forecast stays with the warning's params."""
    await _budget_at(0.22, 6.0, firing_alert={"severity": "high", "long_burn_rate": 6.0}, exhaustion_hours=30.0)

    await _cycles(budget_agent)

    [row] = (await storage.query_audit_entries(AuditQuery(action_types=("budget_warning",)), limit=5)).entries
    assert row.description == "Its budget is down to 22.0% left: deploy fixes only."
    assert "checkout-availability-POST /pay: Runs out in 1.2 days" in row.input_data["forecast"]["summary"]
    assert await _notices(WARNING) == [(WARNING, "Its budget is down to 22.0% left: deploy fixes only.")]


async def test_a_recommendation_follows_as_its_own_sentence(memory_telemetry_store, monkeypatch):
    llm = AsyncMock()
    llm.analyze = AsyncMock(return_value=LLMResponse(content=json.dumps({"service_assessments": [{
        "service": SERVICE, "deployment_recommendation": "Roll back the 14:02 deploy", "reasoning": "It started then",
    }], "overall_summary": "summary"}), model="m", usage={"input_tokens": 1, "output_tokens": 1}))
    monkeypatch.setattr(budget_agent_module, "get_provider_for_scope", lambda *_a, **_k: llm)
    agent = ErrorBudgetAgent()
    agent.status, agent.config = AgentStatus.RUNNING, AgentConfig(policy="auto-approve")
    await _budget_at(0.40, 0.5)

    await _cycles(agent)

    assert llm.analyze.called
    body = "Its budget is down to 40.0% left: deploy with care. Roll back the 14:02 deploy."
    assert await _notices(WARNING) == [(WARNING, body)]
    assert await _lines("budget_warning") == [body]


def _deploy_burned(zone: str, left: float) -> dict[str, object]:
    """The Error Budget agent's analysis when checkout v1.2.3 looks like the cause of a burn, its budget in ``zone``."""
    return {
        "service_assessments": [], "reallocation_recommendations": [], "active_freezes": [], "forecasts": {}, "trends": {},
        "service_zones": {SERVICE: {"zone": zone, "budget_remaining": left}},
        "deploy_correlations": [{
            "deploy_service": SERVICE, "deploy_version": "1.2.3", "deployed_at": datetime.now(timezone.utc).isoformat(),
            "burn_rate_before": 0.5, "burn_rate_after": 4.0, "burn_rate_change": 3.5, "is_likely_cause": True,
            "correlation_confidence": 0.85,
        }],
        "incident_correlations": [], "overall_summary": "",
    }


@pytest.mark.parametrize(("zone", "left", "body"), [
    # under the orange line: the agent's page says to hold deploys
    ("red", 0.03, "Its budget is down to 3.0% left: hold deploys. Consider rolling back checkout v1.2.3."),
    # green: no advice, as "safe to deploy" beside "Consider rolling back" contradicts itself
    ("green", 0.8, "Its budget is down to 80.0% left. Consider rolling back checkout v1.2.3."),
], ids=["below the orange line", "green"])
async def test_a_warning_about_a_deploy_keeps_the_line_that_names_it(zone, left, body, client, budget_agent):
    await budget_agent.act_on_decided(await budget_agent.decide(_deploy_burned(zone, left)))

    assert await _notices(WARNING) == [(WARNING, body)]
    assert await _home_and_service_page(client, "budget_warning") == (
        [("Raised a budget warning", "Deploy checkout v1.2.3 correlated with burn rate increase of 3.50x (confidence: 85%)")],
    ) * 2


# --- the SLO agent's burn-rate alert -----------------------------------------------------------------


async def test_a_burn_alert_from_the_store_names_its_window(client, heuristic_slo_agent, memory_telemetry_store):
    """2% of requests failing all hour against 0.1% allowed: the hour's alert fires at 20×, and spends the budget."""
    await seed_operation()
    await save_slo(SloType.AVAILABILITY, 0.999)
    now = datetime.now(timezone.utc)
    for minutes in range(1, 60, 4):
        await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=20, at=now - timedelta(minutes=minutes))

    await heuristic_slo_agent.run_cycle()

    # The store holds 5 days of history (seed_operation), so the budget says it's measured over them
    [record] = [n for n in await storage.list_notifications(limit=None) if n.event_type == "slo_alert"]
    assert (record.subject, figures_of(record.body)) == (
        f"{ALERT} (99.9%)", "Burning at 20× over the last hour, with 0% of its budget left (measured over 5 of 30 days). Severity: critical.",
    )
    line = (
        "POST /pay availability (99.9%) is burning at 20× over the last hour, with 0% of its budget left "
        "(measured over 5 of 30 days). Severity: critical."
    )
    assert await _home_and_service_page(client, "burn_rate_alert") == (
        [("Raised a burn-rate alert", line)], [("Raised a burn-rate alert", line)],
    )


async def test_a_burn_alert_from_the_store_on_72_hours_with_a_last_hour_that_burned_none(client, heuristic_slo_agent, memory_telemetry_store):
    """3 failures in 2,000 requests an hour for three days, against 0.1% allowed, and none in the last hour: only
    the 72 h / 6 h alert fires. Its window's burn is the figure, not the last hour's 0."""
    await seed_operation()
    await save_slo(SloType.AVAILABILITY, 0.999)
    now = datetime.now(timezone.utc)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1_000_000, at=now - timedelta(days=4))
    for hours in range(1, 72):
        await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=2000, errors=3, at=now - timedelta(hours=hours, minutes=30))
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=2000, at=now - timedelta(minutes=30))

    [action] = [a for a in await heuristic_slo_agent.run_cycle() if a.action_type == "burn_rate_alert"]

    assert (action.params["burn_rate"], action.params["alert_window"]["long_window_hours"]) == (0.0, 72)
    [record] = [n for n in await storage.list_notifications(limit=None) if n.event_type == "slo_alert"]
    assert (record.subject, figures_of(record.body)) == (
        f"{ALERT} (99.9%)", "Burning at 1.48× over the last 72 hours, with 81.4% of its budget left (measured over 5 of 30 days). Severity: medium.",
    )
    line = (
        "POST /pay availability (99.9%) is burning at 1.48× over the last 72 hours, with 81.4% of its budget left "
        "(measured over 5 of 30 days). Severity: medium."
    )
    assert await _home_and_service_page(client, "burn_rate_alert") == (
        [("Raised a burn-rate alert", line)], [("Raised a burn-rate alert", line)],
    )


# The burn-rate table's rows (benchmarks): long window in hours → short window in minutes, threshold, severity.
_ROWS = {1: (5, 14.4, "critical"), 6: (30, 6.0, "high"), 24: (120, 3.0, "medium"), 72: (360, 1.0, "medium")}


def _firing(operation: str | None, slo_type: str, *, window: int = 1, long_burn: float = 15.0, left: float = 0.62,
            burn: float | None = 14.4) -> dict[str, object]:
    """An SLO on checkout as the SLO agent's observe() gives it, with the row of ``window`` hours firing at
    ``long_burn`` over that window, and ``burn`` over the last hour (None: no requests in it)."""
    short, threshold, severity = _ROWS[window]
    return {
        "slo_id": str(uuid.uuid4()), "slo_name": f"{SERVICE}-{slo_type}-{operation or SERVICE}", "service": SERVICE,
        "operation": operation, "slo_type": slo_type, "budget_remaining": left, "burn_rate": burn,
        "burn_alerts": [{
            "severity": severity, "threshold": threshold, "long_window_hours": window, "short_window_minutes": short,
            "long_burn_rate": long_burn, "short_burn_rate": long_burn,
        }],
    }


async def _alerted(agent, budgets: list[dict[str, object]]) -> tuple[str, str, str]:
    """The alert the SLO agent raises on these budgets, run as it runs: its notice's title and body, and its
    audit row's description, its line in the activity. The body without its ending, the same on every alert
    (tests/test_alert_text.py)."""
    await agent.act_on_decided(await agent._decide_burn_rate_alerts(budgets))
    [record] = await storage.list_notifications(limit=None)
    [line] = await _lines("burn_rate_alert")
    return record.subject, figures_of(record.body), line


@pytest.mark.parametrize(("budget", "body", "line"), [
    (
        _firing("POST /pay", "availability", window=1, long_burn=15.0),
        "Burning at 15× over the last hour, with 62.0% of its budget left. Severity: critical.",
        "POST /pay availability is burning at 15× over the last hour, with 62.0% of its budget left. Severity: critical.",
    ),
    (
        _firing("POST /pay", "availability", window=6, long_burn=7.25, burn=2.0),
        "Burning at 7.3× over the last 6 hours, with 62.0% of its budget left. Severity: high.",
        "POST /pay availability is burning at 7.3× over the last 6 hours, with 62.0% of its budget left. Severity: high.",
    ),
    (
        _firing("POST /pay", "availability", window=24, long_burn=3.4, burn=1.0),
        "Burning at 3.4× over the last 24 hours, with 62.0% of its budget left. Severity: medium.",
        "POST /pay availability is burning at 3.4× over the last 24 hours, with 62.0% of its budget left. Severity: medium.",
    ),
    (
        _firing("POST /pay", "availability", window=72, long_burn=1.2, burn=0.0),  # the last hour burned none
        "Burning at 1.2× over the last 72 hours, with 62.0% of its budget left. Severity: medium.",
        "POST /pay availability is burning at 1.2× over the last 72 hours, with 62.0% of its budget left. Severity: medium.",
    ),
    (
        _firing("POST /pay", "availability", window=72, long_burn=1.2, burn=None),  # the last hour had no requests
        "Burning at 1.2× over the last 72 hours, with 62.0% of its budget left. Severity: medium.",
        "POST /pay availability is burning at 1.2× over the last 72 hours, with 62.0% of its budget left. Severity: medium.",
    ),
], ids=["1 h", "6 h", "24 h", "72 h, none burned in the last hour", "72 h, no requests in the last hour"])
async def test_an_alert_gives_the_burn_over_the_window_that_fired(budget, body, line, heuristic_slo_agent):
    assert await _alerted(heuristic_slo_agent, [budget]) == (ALERT, body, line)


@pytest.mark.parametrize(("budget", "title", "body", "line"), [
    (
        _firing("GET /cart", "latency", window=24, long_burn=3.24, left=0.315),
        "GET /cart on checkout is burning its latency budget",
        "Burning at 3.2× over the last 24 hours, with 31.5% of its budget left. Severity: medium.",
        "GET /cart latency is burning at 3.2× over the last 24 hours, with 31.5% of its budget left. Severity: medium.",
    ),
    (
        _firing(None, "availability"),
        "checkout is burning its availability budget",
        "Burning at 15× over the last hour, with 62.0% of its budget left. Severity: critical.",
        "checkout availability is burning at 15× over the last hour, with 62.0% of its budget left. Severity: critical.",
    ),
    (
        _firing(SERVICE, "latency"),  # an operation named as its service is the whole service
        "checkout is burning its latency budget",
        "Burning at 15× over the last hour, with 62.0% of its budget left. Severity: critical.",
        "checkout latency is burning at 15× over the last hour, with 62.0% of its budget left. Severity: critical.",
    ),
], ids=["latency on an operation", "availability on the whole service", "operation named as the service"])
async def test_one_slo_burning_is_named_as_the_screens_name_it(budget, title, body, line, heuristic_slo_agent):
    assert await _alerted(heuristic_slo_agent, [budget]) == (title, body, line)


async def test_two_burning_name_the_worst_in_the_title_and_the_other_after(heuristic_slo_agent):
    budgets = [_firing("GET /cart", "latency", window=6, long_burn=6.5), _firing("POST /pay", "availability")]

    assert await _alerted(heuristic_slo_agent, budgets) == (
        ALERT,
        "Burning at 15× over the last hour, with 62.0% of its budget left. Severity: critical. Also burning: GET /cart latency.",
        "POST /pay availability is burning at 15× over the last hour, with 62.0% of its budget left. Severity: critical. "
        "Also burning: GET /cart latency.",
    )


async def test_three_burning_are_counted_and_the_body_names_the_one_its_figures_are_for(heuristic_slo_agent):
    budgets = [
        _firing("GET /cart", "latency", window=6, long_burn=6.5),
        _firing(None, "availability", window=24, long_burn=3.4),
        _firing("POST /pay", "availability"),
    ]
    named = (
        "POST /pay availability is burning at 15× over the last hour, with 62.0% of its budget left. Severity: critical. "
        "Also burning: GET /cart latency, checkout availability."
    )

    assert await _alerted(heuristic_slo_agent, budgets) == ("3 SLOs on checkout are burning their budgets", named, named)


async def test_past_the_names_listed_the_rest_are_counted(heuristic_slo_agent):
    budgets = [_firing("POST /pay", "availability")]
    budgets += [_firing(f"GET /item/{i}", "latency", window=6, long_burn=6.5) for i in range(1, 12)]

    title, body, line = await _alerted(heuristic_slo_agent, budgets)

    names = ", ".join(f"GET /item/{i} latency" for i in range(1, 10))
    named = (
        "POST /pay availability is burning at 15× over the last hour, with 62.0% of its budget left. Severity: critical. "
        f"Also burning: {names} and 2 more."
    )
    assert (title, body, line) == ("12 SLOs on checkout are burning their budgets", named, named)


@pytest.mark.parametrize(("budgets", "line"), [
    (
        [_firing("POST /pay", "availability")],
        "POST /pay availability is burning at 15× over the last hour, with 62.0% of its budget left. Severity: critical.",
    ),
    (
        [
            _firing("GET /cart", "latency", window=6, long_burn=6.5),
            _firing(None, "availability", window=24, long_burn=3.4),
            _firing("POST /pay", "availability"),
        ],
        "POST /pay availability is burning at 15× over the last hour, with 62.0% of its budget left. Severity: critical. "
        "Also burning: GET /cart latency, checkout availability.",
    ),
], ids=["one", "three"])
async def test_an_alert_only_recorded_reads_the_line_it_was_decided_with(budgets, line, client, heuristic_slo_agent):
    """Under record-only nothing is sent: its row reads the line it was decided with, the worst SLO by name."""
    heuristic_slo_agent.config = AgentConfig(policy="record-only")

    await heuristic_slo_agent.act_on_decided(await heuristic_slo_agent._decide_burn_rate_alerts(budgets))

    assert await _home_and_service_page(client, "burn_rate_alert") == (
        [("Would have raised a burn-rate alert", line)], [("Would have raised a burn-rate alert", line)],
    )
    assert await storage.list_notifications(limit=None) == []


async def test_an_alert_decided_before_its_type_was_carried_reads_it_and_the_target_from_the_slo(heuristic_slo_agent):
    slo = await save_slo(SloType.LATENCY, 300.0)
    action = AgentAction(
        id=str(uuid.uuid4()), agent_id=heuristic_slo_agent.id, action_type="burn_rate_alert", description="d",
        params={"slo_id": slo.id, "slo_name": slo.name, "service": SERVICE, "operation": OPERATION,
                "severity": "medium", "burn_rate": 3.0, "budget_remaining": 0.5},
        tenant_id=get_tenant_id(),
    )

    with in_the_gate(heuristic_slo_agent.id):
        await execute_burn_rate_alert(heuristic_slo_agent.id, heuristic_slo_agent.memory, action)

    [record] = await storage.list_notifications(limit=None)
    assert record.subject == "POST /pay on checkout is burning its latency budget (99% under 300 ms)"
    assert await _lines("burn_rate_alert") == [
        "POST /pay latency (99% under 300 ms) is burning at 3× over the last hour, with 50.0% of its budget left. Severity: medium.",
    ]


async def test_slack_gets_the_inbox_words(heuristic_slo_agent, monkeypatch):
    """A high or critical alert pages: Slack shows the title in bold over the body."""
    await storage.save_channel(NotificationChannel(
        id=str(uuid.uuid4()), channel_type="slack", config={"webhook_url": "https://hooks.slack.com/services/T/B/X"},
    ))
    posted: list[dict] = []

    def slack(request: httpx.Request) -> httpx.Response:
        posted.append(json.loads(request.content))
        return httpx.Response(200)

    monkeypatch.setattr(slack_module, "delivery_client", lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(slack)))

    await heuristic_slo_agent.act_on_decided(await heuristic_slo_agent._decide_burn_rate_alerts([
        _firing("POST /pay", "availability"), _firing("GET /cart", "latency", window=6, long_burn=6.5),
    ]))
    await notification_service.stop_background_sends(grace_seconds=5)

    records = await storage.list_notifications(limit=None)
    assert sorted((record.channel_type, record.status) for record in records) == [("in_app", "sent"), ("slack", "sent")]
    assert len({(record.subject, record.body) for record in records}) == 1
    [post] = posted
    assert {**post, "text": figures_of(post["text"])} == {
        "text": "*POST /pay on checkout is burning its availability budget*\n"
                "Burning at 15× over the last hour, with 62.0% of its budget left. Severity: critical. Also burning: GET /cart latency.",
    }  # no "channel": the alert is for "ops-team", which is no Slack channel, so the webhook's own stands


# --- the SLO agent's target recommendation and risk warning -----------------------------------------------

TIGHTER = "POST /pay on checkout could hold a tighter availability target"
TIGHTER_LATENCY = "POST /pay on checkout could hold a tighter latency target"
AT_RISK = "POST /pay on checkout may not hold its availability target"
AT_RISK_LATENCY = "POST /pay on checkout may not hold its latency target"
RECOMMENDED, WARNED = "Recommended a new SLO target", "Warned that an SLO is at risk"


async def _two_weeks(store, *, before: dict, after: dict | Callable[[int], dict]) -> None:
    """One weighted batch an hour for 14 days: ``before`` the first 7, ``after`` the last 7, each an error rate, a
    latency, ``slow``, the (share, ms) of its requests that are slow, and ``requests``, 1,000 unless it says (``after``
    can be a function of the hours ago giving one). Each is in the middle of its clock hour, so the hours the agent
    reads as the last 7 days are the ``after`` ones whatever the minute (they're read by the hour each starts). The
    oldest hour of each week has none, so the weeks read the same if the clock hour turns before the agent runs: the
    hour that turn moves out of its week is an empty one."""
    hour = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    for hours_ago in range(2, 14 * 24 - 1):
        if hours_ago == 7 * 24 - 1:
            continue
        shape = after if hours_ago < 7 * 24 else before
        if callable(shape):
            shape = shape(hours_ago)
        requests = shape.get("requests", 1000)
        at = hour - timedelta(hours=hours_ago) + timedelta(minutes=30)
        slow = shape.get("slow", [])
        await write_traffic(
            store, SERVICE, OPERATION, requests=requests * (1 - sum(share for share, _ in slow)),
            errors=requests * shape.get("error_rate", 0.0), latency_ms=shape.get("latency_ms", 100.0), at=at,
        )
        for share, ms in slow:
            await write_traffic(store, SERVICE, OPERATION, requests=requests * share, latency_ms=ms, at=at)


async def _week_on_week(agent, store, slo_type: SloType, target: float, *, before: dict, after: dict) -> list[AgentAction]:
    """An SLO on POST /pay, two weeks of traffic that shifts between them, and a cycle of the agent: what it did."""
    await seed_operation()
    await save_slo(slo_type, target)
    await _two_weeks(store, before=before, after=after)
    return await agent.run_cycle()


def _shift(metric: str, before: float, after: float, operation: str | None = OPERATION) -> dict:
    """The shift analyze_baseline_shifts finds in 14 days of hourly readings: ``before`` the first 7, ``after`` the last."""
    now = datetime.now(timezone.utc)
    history = [
        {"timestamp": (now - timedelta(hours=h, minutes=30)).isoformat(), metric: after if h < 7 * 24 else before}
        for h in range(1, 14 * 24)
    ]
    [shift] = [s for s in analyze_baseline_shifts({(SERVICE, operation): history}, now) if s["metric"] == metric]
    return shift


async def _whole_service(target: float) -> SloDefinition:
    """An availability SLO on the whole of checkout."""
    await seed_operation()
    slo = SloDefinition(
        id=str(uuid.uuid4()), name=f"{SERVICE}-availability", service_name=SERVICE, operation_name=None,
        slo_type=SloType.AVAILABILITY, target=target,
    )
    await storage.save_slo(slo)
    return slo


def _made(actions: list[AgentAction], action_type: str) -> AgentAction:
    [action] = [a for a in actions if a.action_type == action_type]
    return action


async def test_a_tighter_target_names_it_and_the_errors_behind_it(client, heuristic_slo_agent, memory_telemetry_store):
    """The hourly error rate fell from 0.50% to 0.10%: 3 times the new rate leaves 99.7%. The figures are the
    averages of the hours the agent compares, and the words say so."""
    actions = await _week_on_week(
        heuristic_slo_agent, memory_telemetry_store, SloType.AVAILABILITY, 0.995,
        before={"error_rate": 0.005}, after={"error_rate": 0.001},
    )

    assert await _notices(TIGHTER) == [(TIGHTER, (
        "Suggested target: 99.7% in place of 99.5%. "
        "Its hourly error rate fell to an average of 0.10% over the last 7 days, from 0.50% the 7 days before."
    ))]
    line = "Suggested 99.7% in place of 99.5% for POST /pay availability."
    assert await _home_and_service_page(client, "recommend_target_adjustment") == ([(RECOMMENDED, line)], [(RECOMMENDED, line)])
    # What the action returns, and the agent's own reasoning that the trends route serves, keep their words
    action = _made(actions, "recommend_target_adjustment")
    assert action.result == f"Target adjustment recommendation for SLO {action.params['slo_id']}: 99.5% -> 99.7%"
    reasoning = "error_rate improved 80.0% (from 0.50% to 0.10%). Consider tightening SLO target."
    assert action.params["reasoning"] == reasoning
    [adjustment] = (await client.get("/api/agents/slo-agent/trends")).json()["data"]["target_adjustments"]
    assert adjustment["reasoning"] == reasoning


async def test_the_figures_are_the_average_of_the_hourly_readings(heuristic_slo_agent, memory_telemetry_store):
    """What the agent compares, and the notice names: each hour's error rate counts the same, however busy the
    hour. The last 7 days alternate 4,750 requests with none failed and 250 with 1 failed (0.4%), so the hourly
    error rate averages 0.20%, though 0.02% of those hours' requests failed."""
    from agenttel_server.agents.slo.formatting import format_error_rate

    await seed_operation()
    await save_slo(SloType.AVAILABILITY, 0.99)
    quiet, busy = {"requests": 250, "error_rate": 0.004}, {"requests": 4750}
    await _two_weeks(
        memory_telemetry_store, before={"error_rate": 0.005}, after=lambda hours_ago: quiet if hours_ago % 2 else busy,
    )

    await heuristic_slo_agent.run_cycle()

    assert await _notices(TIGHTER) == [(TIGHTER, (
        "Suggested target: 99.4% in place of 99%. "
        "Its hourly error rate fell to an average of 0.20% over the last 7 days, from 0.50% the 7 days before."
    ))]
    # The hours the agent reads as the last 7 days: 2 to 166 hours ago (the 167th is empty), 83 busy and 82
    # quiet. A window from now - 7 days reads whole minutes from 7 days back, so it would count hour 168's
    # requests too, the newest of the week before, whenever the clock is before 31 minutes past.
    now = datetime.now(timezone.utc)
    hour = now.replace(minute=0, second=0, microsecond=0)
    [week] = (await sli_window(
        get_tenant_id(), [OperationKey(SERVICE, OPERATION)], hour - timedelta(hours=7 * 24 - 1), hour, now=now,
    )).values()
    assert week.total == pytest.approx(83 * 4750 + 82 * 250)
    assert week.errors == pytest.approx(82)
    assert format_error_rate(week.errors / week.total) == "0.02%"


async def test_a_tighter_latency_target_names_the_p99_behind_it(client, heuristic_slo_agent, memory_telemetry_store):
    """p99 300 → 180 ms under a 400 ms threshold. The suggestion is the one that leaves half the budget over the
    14 days, whose slow first week is in them; the p99s are the histogram's, as the services page reads them."""
    actions = await _week_on_week(
        heuristic_slo_agent, memory_telemetry_store, SloType.LATENCY, 400.0,
        before={"latency_ms": 300.0}, after={"latency_ms": 180.0},
    )

    assert await _notices(TIGHTER_LATENCY) == [(TIGHTER_LATENCY, (
        "Suggested target: 99% under 302 ms in place of 99% under 400 ms. "
        "Its hourly p99 fell to an average of 179 ms over the last 7 days, from 301 ms the 7 days before."
    ))]
    line = "Suggested 99% under 302 ms in place of 99% under 400 ms for POST /pay latency."
    assert await _home_and_service_page(client, "recommend_target_adjustment") == ([(RECOMMENDED, line)], [(RECOMMENDED, line)])
    action = _made(actions, "recommend_target_adjustment")
    assert action.result == (
        f"Target adjustment recommendation for SLO {action.params['slo_id']}: 99% under 400 ms -> 99% under 302 ms"
    )
    assert action.params["reasoning"] == "latency_p99_ms improved 40.5% (from 301 ms to 179 ms). Consider tightening SLO target."


async def test_an_availability_warning_says_what_its_target_allows(client, heuristic_slo_agent, memory_telemetry_store):
    """The hourly error rate rose from 0.25% to 0.40% under a 99% target, which allows 1%: the warning says both,
    so an SLO still met reads as met."""
    actions = await _week_on_week(
        heuristic_slo_agent, memory_telemetry_store, SloType.AVAILABILITY, 0.99,
        before={"error_rate": 0.0025}, after={"error_rate": 0.004},
    )

    body = (
        "Suggested target: 98.5% in place of 99%. "
        "Its hourly error rate rose to an average of 0.40% over the last 7 days, from 0.25% the 7 days before. "
        "Its target allows 1%."
    )
    assert await _notices(AT_RISK) == [(AT_RISK, body)]
    # The warning keeps the words it was sent with, for the SLO page's note
    [rec] = heuristic_slo_agent.memory.get("recommendations")
    assert (rec["title"], rec["body"]) == (AT_RISK, body)
    line = "Suggested 98.5% in place of 99% for POST /pay availability."
    assert await _home_and_service_page(client, "slo_risk_warning") == ([(WARNED, line)], [(WARNED, line)])
    action = _made(actions, "slo_risk_warning")
    assert action.result == "SLO risk warning for POST /pay on checkout: baseline degraded 60.0%"
    assert action.params["reasoning"] == "error_rate degraded 60.0% (from 0.25% to 0.40%). Current SLO target may become unachievable."


async def test_a_latency_warning_names_the_threshold_that_would_hold(client, heuristic_slo_agent, memory_telemetry_store):
    """p99 100 → 150 ms over a 120 ms threshold: the budget's spent, and 200 ms, twice the normal p99, would hold."""
    actions = await _week_on_week(
        heuristic_slo_agent, memory_telemetry_store, SloType.LATENCY, 120.0,
        before={"latency_ms": 100.0}, after={"latency_ms": 150.0},
    )

    assert await _notices(AT_RISK_LATENCY) == [(AT_RISK_LATENCY, (
        "Suggested target: 99% under 200 ms in place of 99% under 120 ms. "
        "Its hourly p99 rose to an average of 151 ms over the last 7 days, from 100 ms the 7 days before."
    ))]
    line = "Suggested 99% under 200 ms in place of 99% under 120 ms for POST /pay latency."
    assert await _home_and_service_page(client, "slo_risk_warning") == ([(WARNED, line)], [(WARNED, line)])
    assert _made(actions, "slo_risk_warning").result == "SLO risk warning for POST /pay on checkout: baseline degraded 50.9%"


@pytest.mark.parametrize(("target", "before", "after", "title", "body"), [
    (4000.0, 2400.0, 1700.0, TIGHTER_LATENCY,
     "Suggested target: 99% under 2410 ms in place of 99% under 4000 ms. "
     "Its hourly p99 fell to an average of 1.7 s over the last 7 days, from 2.4 s the 7 days before."),
    (1000.0, 800.0, 1300.0, AT_RISK_LATENCY,
     "Suggested target: 99% under 1597 ms in place of 99% under 1000 ms. "
     "Its hourly p99 rose to an average of 1.3 s over the last 7 days, from 798 ms the 7 days before."),
    (30_000.0, 16_800.0, 12_400.0, TIGHTER_LATENCY,
     "Suggested target: 99% under 16926 ms in place of 99% under 30000 ms. "
     "Its hourly p99 fell to an average of 12.5 s over the last 7 days, from 16.9 s the 7 days before."),
], ids=["tighter", "at risk", "tighter, over 10 s"])
async def test_a_p99_over_a_second_reads_in_seconds_as_the_services_page_shows_it(
    target, before, after, title, body, heuristic_slo_agent, memory_telemetry_store,
):
    """The targets read as the SLO page states them, in ms; the p99s as the services page shows them."""
    await _week_on_week(
        heuristic_slo_agent, memory_telemetry_store, SloType.LATENCY, target,
        before={"latency_ms": before}, after={"latency_ms": after},
    )

    assert await _notices(title) == [(title, body)]


@pytest.mark.parametrize(("target", "before", "after", "body"), [
    (0.99, 0.0025, 0.004, "Suggested target: 98.5% in place of 99%. "
                          "Its hourly error rate rose to an average of 0.40% over the last 7 days, from 0.25% the 7 days before. "
                          "Its target allows 1%."),
    (0.995, 0.0015, 0.002, "Suggested target: 99.4% in place of 99.5%. "
                           "Its hourly error rate rose to an average of 0.20% over the last 7 days, from 0.15% the 7 days before. "
                           "Its target allows 0.5%."),
    (0.9995, 0.0001, 0.0004, "Suggested target: 99.88% in place of 99.95%. "
                             "Its hourly error rate rose to an average of 0.04% over the last 7 days, from 0.01% the 7 days before. "
                             "Its target allows 0.05%."),
    # 3 x 0.43% leaves 98.71%, and 3 x 0.041% leaves 99.877%: each suggests the step under it
    (0.99, 0.0025, 0.0043, "Suggested target: 98.5% in place of 99%. "
                           "Its hourly error rate rose to an average of 0.43% over the last 7 days, from 0.25% the 7 days before. "
                           "Its target allows 1%."),
    (0.9995, 0.0001, 0.00041, "Suggested target: 99.87% in place of 99.95%. "
                              "Its hourly error rate rose to an average of 0.04% over the last 7 days, from 0.01% the 7 days before. "
                              "Its target allows 0.05%."),
], ids=["99%", "99.5%", "99.95%", "98.71% on the steps", "99.877% rounded down"])
async def test_what_an_availability_target_allows_reads_with_the_digits_it_has(target, before, after, body, heuristic_slo_agent):
    await _whole_service(target)

    await heuristic_slo_agent.act_on_decided(
        await heuristic_slo_agent._decide_target_adjustments([_shift("error_rate", before, after, None)]),
    )

    assert await _notices("checkout may not hold its availability target") == [("checkout may not hold its availability target", body)]


async def test_a_tighter_availability_target_is_suggested_on_the_agents_steps(heuristic_slo_agent):
    """3 times an average of 0.40% leaves 98.8%, between two of the agent's steps: a 98% target is suggested the
    step under it, 98.5%, in the same words."""
    await _whole_service(0.98)

    await heuristic_slo_agent.act_on_decided(
        await heuristic_slo_agent._decide_target_adjustments([_shift("error_rate", 0.01, 0.004, None)]),
    )

    assert await _notices("checkout could hold a tighter availability target") == [(
        "checkout could hold a tighter availability target",
        "Suggested target: 98.5% in place of 98%. "
        "Its hourly error rate fell to an average of 0.40% over the last 7 days, from 1.00% the 7 days before.",
    )]


async def test_no_tighter_target_is_suggested_where_the_step_under_what_the_baseline_allows_is_the_target(
    heuristic_slo_agent,
):
    """A 98.5% target, and an average down to 0.40%: 3 times that leaves 98.8%, and the step under it is 98.5%,
    the target itself. There's no tighter step to suggest, so nothing is sent."""
    await _whole_service(0.985)

    assert await heuristic_slo_agent._decide_target_adjustments([_shift("error_rate", 0.01, 0.004, None)]) == []


async def test_a_target_the_worse_baseline_still_allows_gets_no_warning(heuristic_slo_agent):
    """A 98.75% target, off the agent's steps, and an average up from 0.25% to 0.40%: 3 times that leaves 98.8%,
    so the target still fits and nothing is sent, though the step a suggestion rounds down to, 98.5%, is under
    it. Whether a warning is sent is decided as before."""
    await _whole_service(0.9875)

    assert await heuristic_slo_agent._decide_target_adjustments([_shift("error_rate", 0.0025, 0.004, None)]) == []


@pytest.mark.parametrize(("target", "before", "after"), [
    # 3 x 0.334% leaves 98.998%, 99% to the nearest 0.01 points: the target still fits
    (0.99, 0.0025, 0.00334),
    # 3 x 5% leaves 85%, held to the 90% an SLO accepts: there's nothing under a 90% target to suggest
    (0.90, 0.04, 0.05),
], ids=["99% to the nearest 0.01 points", "the 90% floor"])
async def test_a_warning_is_decided_as_before_at_its_edges(target, before, after, heuristic_slo_agent):
    """Whether a warning is sent is decided on what 3 times the average leaves, to the nearest 0.01 points and
    kept within 90% to 99.99%, as before suggestions were rounded down onto the steps: where that is the target
    itself, nothing is sent."""
    await _whole_service(target)

    assert await heuristic_slo_agent._decide_target_adjustments([_shift("error_rate", before, after, None)]) == []


async def test_an_error_rate_under_a_hundredth_of_a_percent_reads_as_under_it(heuristic_slo_agent, memory_telemetry_store):
    """About 7 errors a week at 100,000 requests an hour is 0.00004% of requests. The services page shows that as
    "<0.01%", and so does the agent's own reasoning: the notice doesn't say there were none."""
    actions = await _week_on_week(
        heuristic_slo_agent, memory_telemetry_store, SloType.AVAILABILITY, 0.999,
        before={"error_rate": 0.0002}, after={"error_rate": 0.0000004},
    )

    assert await _notices(TIGHTER) == [(TIGHTER, (
        "Suggested target: 99.99% in place of 99.9%. "
        "Its hourly error rate fell to an average of <0.01% over the last 7 days, from 0.02% the 7 days before."
    ))]
    assert _made(actions, "recommend_target_adjustment").params["reasoning"] == (
        "error_rate improved 99.8% (from 0.02% to <0.01%). Consider tightening SLO target."
    )


@pytest.mark.parametrize(("target", "before", "after", "title", "body"), [
    (0.9999, 0.0000004, 0.0002, "checkout may not hold its availability target",
     "Suggested target: 99.94% in place of 99.99%. "
     "Its hourly error rate rose to an average of 0.02% over the last 7 days, from <0.01% the 7 days before. "
     "Its target allows 0.01%."),
    (0.99999, 0.0000002, 0.0000004, "checkout may not hold its availability target",
     "Suggested target: 99.99% in place of 99.999%. "
     "Its hourly error rate rose to an average of <0.01% over the last 7 days, from <0.01% the 7 days before. "
     "Its target allows 0.001%."),
    (0.999, 0.0002, 0.0, "checkout could hold a tighter availability target",
     "Suggested target: 99.99% in place of 99.9%. "
     "Its hourly error rate fell to an average of 0.00% over the last 7 days, from 0.02% the 7 days before."),
], ids=["rose from under 0.01%", "rose to under 0.01%", "fell to none"])
async def test_an_error_rate_reads_none_only_when_there_were_none(target, before, after, title, body, heuristic_slo_agent):
    await _whole_service(target)

    await heuristic_slo_agent.act_on_decided(
        await heuristic_slo_agent._decide_target_adjustments([_shift("error_rate", before, after, None)]),
    )

    assert await _notices(title) == [(title, body)]


async def test_a_suggestion_decided_without_its_means_reads_them_to_6_places(heuristic_slo_agent):
    """One decided before its params kept the means as measured, say waiting for an approval, has its figures to
    6 places."""
    await _whole_service(0.995)
    [action] = await heuristic_slo_agent._decide_target_adjustments([_shift("error_rate", 0.005, 0.001, None)])
    del action.params["previous_mean"], action.params["current_mean"]

    await heuristic_slo_agent.act_on_decided([action])

    assert await _notices("checkout could hold a tighter availability target") == [(
        "checkout could hold a tighter availability target",
        "Suggested target: 99.7% in place of 99.5%. "
        "Its hourly error rate fell to an average of 0.10% over the last 7 days, from 0.50% the 7 days before.",
    )]


@pytest.mark.parametrize(("target", "before", "after", "action_type", "title", "body", "row", "result"), [
    (
        0.995, 0.005, 0.001, "recommend_target_adjustment", "checkout could hold a tighter availability target",
        "Suggested target: 99.7% in place of 99.5%. "
        "Its hourly error rate fell to an average of 0.10% over the last 7 days, from 0.50% the 7 days before.",
        (RECOMMENDED, "Suggested 99.7% in place of 99.5% for checkout availability."),
        "Target adjustment recommendation for SLO {slo_id}: 99.5% -> 99.7%",
    ),
    (
        0.99, 0.0025, 0.004, "slo_risk_warning", "checkout may not hold its availability target",
        "Suggested target: 98.5% in place of 99%. "
        "Its hourly error rate rose to an average of 0.40% over the last 7 days, from 0.25% the 7 days before. "
        "Its target allows 1%.",
        (WARNED, "Suggested 98.5% in place of 99% for checkout availability."),
        "SLO risk warning for  on checkout: baseline degraded 60.0%",  # its result keeps its words, the gap too
    ),
], ids=["tighter", "at risk"])
async def test_an_slo_on_the_whole_service_is_named_by_its_service(
    target, before, after, action_type, title, body, row, result, client, heuristic_slo_agent,
):
    """Not " on checkout", as the notice of an SLO with no operation read before."""
    slo = await _whole_service(target)

    [action] = await heuristic_slo_agent.act_on_decided(
        await heuristic_slo_agent._decide_target_adjustments([_shift("error_rate", before, after, None)]),
    )

    assert await _notices(title) == [(title, body)]
    assert await _home_and_service_page(client, action_type) == ([row], [row])
    assert action.result == result.format(slo_id=slo.id)


async def _slow_tail(agent, store, modes: list[tuple[float, float]]) -> None:
    """Three days of 1,000 requests an hour on POST /pay: ``modes`` of (share, ms) slow, the rest at 100 ms, under a
    150 ms SLO that leaves 10% of its budget; the agent's hourly readings from the store, as observe() reads them."""
    await seed_operation(history=False)
    now = datetime.now(timezone.utc)
    for h in range(1, 72):
        at = now - timedelta(hours=h, minutes=1)
        await write_traffic(store, SERVICE, OPERATION, requests=1000 * (1 - sum(s for s, _ in modes)), latency_ms=100.0, at=at)
        for share, ms in modes:
            await write_traffic(store, SERVICE, OPERATION, requests=1000 * share, latency_ms=ms, at=at)
    await save_slo(SloType.LATENCY, 150.0)
    key = OperationKey(SERVICE, OPERATION)
    agent._histories_by_tenant[get_tenant_id()] = await baseline_histories(get_tenant_id(), [key], now)


# Its traffic begins 71 h 1 min ago: "the last 2 days", rounded down as the card's Data row is
@pytest.mark.parametrize(("modes", "body"), [
    (
        [(0.009, 800.0)],
        "0.9% of requests over the last 2 days take about 800 ms, so 99% under 150 ms leaves 10% of the budget. "
        "Raising it far enough to leave half would mean the SLO no longer sees those requests.",
    ),
    (
        [(0.0045, 500.0), (0.0045, 900.0)],
        "0.9% of requests over the last 2 days take about 500 ms, so 99% under 150 ms leaves 10% of the budget. "
        "Leaving half would take about 500 ms, over twice the normal p99 of 100 ms, so no new threshold is suggested.",
    ),
], ids=["a gap", "over twice the normal p99"])
async def test_a_warning_past_the_cap_says_why_it_suggests_no_target(modes, body, client, heuristic_slo_agent, memory_telemetry_store):
    """Its body is the agent's words for the cap, as a latency proposal's; its line says no target was suggested."""
    await _slow_tail(heuristic_slo_agent, memory_telemetry_store, modes)

    [action] = await heuristic_slo_agent.act_on_decided(
        await heuristic_slo_agent._decide_target_adjustments([_shift("latency_p99_ms", 80.0, 100.0)]),
    )

    assert await _notices(AT_RISK_LATENCY) == [(AT_RISK_LATENCY, body)]
    # The warning keeps the agent's reason it was sent with, for the SLO page's note, and suggests no target
    [rec] = heuristic_slo_agent.memory.get("recommendations")
    assert (rec["title"], rec["body"]) == (AT_RISK_LATENCY, body) and rec["new_target"] is None
    line = "No new target suggested for POST /pay latency."
    assert await _home_and_service_page(client, "slo_risk_warning") == ([(WARNED, line)], [(WARNED, line)])
    assert action.result == "SLO risk warning for POST /pay on checkout: baseline degraded 25.0%"
    assert action.params["suggested_target"] is None


@pytest.mark.parametrize(("slow", "body"), [
    (
        [(0.009, 800.0)],
        "0.9% of requests over the last 13 days take about 800 ms, so 99% under 150 ms leaves 10% of the budget. "
        "Raising it far enough to leave half would mean the SLO no longer sees those requests.",
    ),
    (
        [(0.0045, 500.0), (0.0045, 900.0)],
        "0.9% of requests over the last 13 days take about 500 ms, so 99% under 150 ms leaves 10% of the budget. "
        "Leaving half would take about 500 ms, over twice the normal p99 of 80 ms, so no new threshold is suggested.",
    ),
], ids=["a gap", "over twice the normal p99"])
async def test_a_warning_past_the_cap_in_a_cycle_reads_the_two_weeks_it_compares(slow, body, heuristic_slo_agent, memory_telemetry_store):
    """A warning needs readings in both weeks, so in a cycle its words for the cap read the two weeks: the slow
    share all along, the rest at 80 ms the first week and 100 ms the last. They begin 13 d 23 h 30 min ago, so
    "the last 13 days", rounded down as the card's Data row is."""
    await _week_on_week(
        heuristic_slo_agent, memory_telemetry_store, SloType.LATENCY, 150.0,
        before={"latency_ms": 80.0, "slow": slow}, after={"latency_ms": 100.0, "slow": slow},
    )

    assert await _notices(AT_RISK_LATENCY) == [(AT_RISK_LATENCY, body)]


async def test_a_recommendation_only_recorded_reads_the_line_it_was_decided_with(client, heuristic_slo_agent, memory_telemetry_store):
    """Under record-only nothing is sent: its row reads the suggestion."""
    heuristic_slo_agent.config = AgentConfig(policy="record-only")

    await _week_on_week(
        heuristic_slo_agent, memory_telemetry_store, SloType.AVAILABILITY, 0.995,
        before={"error_rate": 0.005}, after={"error_rate": 0.001},
    )

    line = "Suggested 99.7% in place of 99.5% for POST /pay availability."
    assert await _home_and_service_page(client, "recommend_target_adjustment") == (
        [("Would have recommended a new SLO target", line)], [("Would have recommended a new SLO target", line)],
    )
    assert await _notices(TIGHTER) == []


async def test_a_recommendation_and_a_warning_stay_in_the_bell_and_their_events_keep_their_data(heuristic_slo_agent, monkeypatch):
    """Neither pages: with Slack set up they're still only in the bell. Their events carry the same data as before."""
    await storage.save_channel(NotificationChannel(
        id=str(uuid.uuid4()), channel_type="slack", config={"webhook_url": "https://hooks.slack.com/services/T/B/X"},
    ))
    posted: list[dict] = []

    def slack(request: httpx.Request) -> httpx.Response:
        posted.append(json.loads(request.content))
        return httpx.Response(200)

    events: list[tuple[str, dict]] = []

    async def publish(event_type, data, agent_id=None, **_):
        events.append((event_type, data))

    from agenttel_server.agents.slo import handlers as slo_handlers

    monkeypatch.setattr(slack_module, "delivery_client", lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(slack)))
    monkeypatch.setattr(slo_handlers.event_bus, "publish", publish)
    whole = await _whole_service(0.995)
    pay = await save_slo(SloType.AVAILABILITY, 0.99)

    await heuristic_slo_agent.act_on_decided(await heuristic_slo_agent._decide_target_adjustments([
        _shift("error_rate", 0.005, 0.001, None), _shift("error_rate", 0.0025, 0.004),
    ]))
    await notification_service.stop_background_sends(grace_seconds=5)

    assert posted == []
    assert sorted((n.channel_type, n.event_type, n.severity, n.link) for n in await storage.list_notifications(limit=None)) == [
        ("in_app", "agent_action", "info", f"/slos/{whole.id}"), ("in_app", "slo_alert", "medium", f"/slos/{pay.id}"),
    ]
    assert events == [
        ("target_recommendation", {
            "slo_id": whole.id, "service": SERVICE, "operation": "", "slo_type": "availability", "old_target": 0.995,
            "new_target": 0.997, "direction": "tighten", "change_pct": -80.0,
        }),
        ("slo_risk_warning", {
            "slo_id": pay.id, "service": SERVICE, "operation": OPERATION, "slo_type": "availability",
            "current_target": 0.99, "suggested_target": 0.985, "change_pct": 60.0,
        }),
    ]


@pytest.mark.parametrize(("ms", "shown"), [
    (658.6329136143916, "659 ms"), (2.345, "2.3 ms"), (0.33, "0.33 ms"), (0.05, "0.05 ms"), (0.29817034202517106, "0.3 ms"),
    (0.004, "<0.01 ms"), (0.0, "0 ms"), (12.5, "13 ms"), (2.0, "2 ms"), (1700.0, "1.7 s"), (999.7, "1 s"),
    (9_949.0, "9.9 s"), (9_950.0, "10 s"), (9_999.0, "10 s"), (12_400.0, "12.4 s"), (10_683.0, "10.7 s"),
    (10_501.0, "10.5 s"), (59_949.0, "59.9 s"), (10_000.0, "10 s"), (21_000.0, "21 s"), (59_960.0, "60 s"),
    (60_000.0, "60 s"), (75_400.0, "75 s"), (125_600.0, "126 s"), (float("nan"), "—"),
], ids=["whole ms", "0.1 ms", "0.01 ms", "0.01 ms, small", "0.01 ms, no trailing zero", "under 0.01", "none",
        "a half rounds up", "no trailing zero", "seconds", "a second", "0.1 s to 9.95 s", "10 s from 9.95 s",
        "10 s up to 10 s", "0.1 s from 10 s", "0.1 s, rounded up", "0.1 s, rounded down", "0.1 s up to 59.95 s",
        "no trailing zero from 10 s", "a whole second from 10 s", "a minute from 59.95 s", "a minute",
        "whole seconds from a minute", "whole seconds, rounded", "no figure"])
def test_a_p99_reads_as_the_services_page_shows_it(ms, shown):
    """formatMs's figure, and its cases."""
    from agenttel_server.agents.slo.formatting import format_p99

    assert format_p99(ms) == shown


@pytest.mark.parametrize(("fraction", "shown"), [
    (0.001, "0.10%"), (0.9947, "99.47%"), (0.00125, "0.13%"), (0.0, "0.00%"), (1.0, "100.00%"), (0.999999, ">99.99%"),
    (0.000001, "<0.01%"), (-0.000001, "0.00%"), (float("nan"), "—"),
], ids=["two decimals", "a figure", "a half rounds up", "none", "all", "never all", "never none", "not below none", "no figure"])
def test_an_error_rate_reads_as_the_services_page_shows_it(fraction, shown):
    """formatPercent's figure, two decimals, and its cases."""
    from agenttel_server.agents.slo.formatting import format_error_rate

    assert format_error_rate(fraction) == shown
