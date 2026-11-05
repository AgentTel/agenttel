"""The built-in agents' notices say what happened and where, then how bad and what to do, in plain words.

    Error Budget agent ─┬─ records a freeze ─▶ Deployment freeze recorded on checkout
    │                   │                      Its budget is down to 4.2% left, burning at 3.1×. No deploys until it's back above 15%.
    │                   ├─ lifts one ────────▶ Deployment freeze lifted on checkout
    │                   │                      Its budget is back to 18.4% left. Deploys can go ahead.
    │                   └─ warns ────────────▶ Budget warning on checkout
    │                                          Its budget is down to 40.0% left: deploy with care.
    SLO agent ── burn-rate alert ────────────▶ POST /pay on checkout is burning its availability budget
                                               Burning at 20×, with 0% of its budget left. Severity: critical.

Each notice here comes from the agent that writes it, run as it runs, and is read back from what was
sent: the inbox's record, and the Slack message for an alert that pages.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import httpx
import pytest

from agenttel_server.agents.error_budget import agent as budget_agent_module
from agenttel_server.agents.error_budget.agent import ErrorBudgetAgent
from agenttel_server.agents.registry import agent_registry
from agenttel_server.agents.slo.handlers import execute_burn_rate_alert
from agenttel_server.data.storage import storage
from agenttel_server.llm.base import LLMResponse
from agenttel_server.models.agent import AgentAction, AgentConfig, AgentStatus
from agenttel_server.models.approval import ApprovalDecision
from agenttel_server.models.audit import AuditQuery
from agenttel_server.models.notification import NotificationChannel
from agenttel_server.models.slo import SloBudget, SloDefinition, SloType
from agenttel_server.platform.approval import approval_workflow
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.dispatchers import slack as slack_module
from agenttel_server.platform.notifications import notification_service
from agenttel_server.platform.slo.windows import format_budget_left, format_burn
from tests.sli_traffic import OPERATION, SERVICE, save_slo, seed_operation, write_traffic

FREEZE = "Deployment freeze recorded on checkout"
LIFT = "Deployment freeze lifted on checkout"
WARNING = "Budget warning on checkout"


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


# --- the Error Budget agent records a freeze ---------------------------------------------------------


async def test_a_freeze_the_agent_records_says_its_budget_its_burn_and_when_it_lifts(budget_agent, memory_telemetry_store):
    await _budget_at(0.042, 3.1)

    await _cycles(budget_agent)

    assert await _notices(FREEZE) == [
        (FREEZE, "Its budget is down to 4.2% left, burning at 3.1×. No deploys until it's back above 15%."),
    ]


async def test_a_freeze_on_an_hour_without_requests_says_so(budget_agent, memory_telemetry_store):
    await _budget_at(0.042, None)

    await _cycles(budget_agent)

    assert await _notices(FREEZE) == [
        (FREEZE, "Its budget is down to 4.2% left, with no requests in the last hour. No deploys until it's back above 15%."),
    ]


async def test_a_spent_budget_reads_0_percent(budget_agent, memory_telemetry_store):
    await _budget_at(0.0, 12.0)

    await _cycles(budget_agent)

    assert await _notices(FREEZE) == [(FREEZE, "Its budget is down to 0% left, burning at 12×. No deploys until it's back above 15%.")]


@pytest.mark.parametrize(("burn", "shown"), [(5.0, "5×"), (1.5, "1.5×"), (0.0, "0×")])
async def test_a_freezes_burn_reads_as_the_screens_show_it(burn, shown, budget_agent, memory_telemetry_store):
    await _budget_at(0.042, burn)

    await _cycles(budget_agent)

    assert await _notices(FREEZE) == [
        (FREEZE, f"Its budget is down to 4.2% left, burning at {shown}. No deploys until it's back above 15%."),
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
        (FREEZE, f"Its budget is down to 18.0% left, burning at 3.1×. No deploys until it's back above {line}."),
    ]


# --- ... and lifts one -------------------------------------------------------------------------------


async def test_a_freeze_the_agent_lifts_says_the_budget_it_recovered_to(budget_agent, memory_telemetry_store):
    await _budget_at(0.184, 0.5)
    await storage.start_deploy_freeze(SERVICE, reason="Enforce deployment freeze", started_by=budget_agent.id)

    await _cycles(budget_agent, 1)

    assert await storage.get_active_deploy_freeze(SERVICE) is None
    assert await _notices(LIFT) == [(LIFT, "Its budget is back to 18.4% left. Deploys can go ahead.")]


@pytest.fixture
def registered(budget_agent):
    """The agent registered, as at startup, so a person's approval runs through it."""
    before = agent_registry.get(budget_agent.id)
    agent_registry.register(budget_agent)
    yield budget_agent
    agent_registry.unregister(budget_agent.id)
    if before is not None:
        agent_registry.register(before)


async def test_an_override_a_person_approved_reads_no_budget_it_didnt_read(client, registered, memory_telemetry_store):
    await storage.start_deploy_freeze(SERVICE, reason="Enforce deployment freeze", started_by=registered.id)
    assert (await client.post(f"/api/error-budget/services/{SERVICE}/override")).status_code == 200
    [request] = await approval_workflow.list_pending()

    resolved = await approval_workflow.resolve(request.id, ApprovalDecision(approved=True, decided_by="sam"))

    assert resolved.execution_status == "executed", resolved.execution_result
    assert await _notices(LIFT) == [(LIFT, "Deploys can go ahead.")]


# --- ... and warns -----------------------------------------------------------------------------------


@pytest.mark.parametrize(("left", "body"), [
    (0.40, "Its budget is down to 40.0% left: deploy with care."),  # between the yellow and green lines
    (0.22, "Its budget is down to 22.0% left: deploy fixes only."),  # between the orange and yellow lines
], ids=["with care", "fixes only"])
async def test_a_warning_gives_the_deploy_advice_of_the_agents_page(left, body, budget_agent, memory_telemetry_store):
    await _budget_at(left, 0.5)

    await _cycles(budget_agent)

    assert await _notices(WARNING) == [(WARNING, body)]


async def test_a_warning_reads_the_services_own_lines(budget_agent, memory_telemetry_store):
    await budget_agent.memory.set(f"zone_thresholds_{SERVICE}", {"green": 0.6, "yellow": 0.45, "orange": 0.2})
    await _budget_at(0.40, 0.5)  # with care on the agent's lines, fixes only on its own

    await _cycles(budget_agent)

    assert await _notices(WARNING) == [(WARNING, "Its budget is down to 40.0% left: deploy fixes only.")]


async def test_a_frozen_service_is_warned_with_no_advice_but_to_hold(budget_agent, memory_telemetry_store):
    """Under the lift line and frozen: the agent's page says to hold deploys, not to deploy fixes."""
    await _budget_at(0.12, 0.5)
    await storage.start_deploy_freeze(SERVICE, reason="Enforce deployment freeze", started_by=budget_agent.id)

    await _cycles(budget_agent)

    assert await _notices(WARNING) == [(WARNING, "Its budget is down to 12.0% left.")]


async def test_the_agents_own_forecast_isnt_a_recommendation(budget_agent, memory_telemetry_store):
    """Its heuristics recommend the zone's policy, and a critical forecast naming the SLO by its stored name:
    the deploy advice says what that policy does."""
    await _budget_at(0.22, 6.0, firing_alert={"severity": "high", "long_burn_rate": 6.0}, exhaustion_hours=30.0)

    await _cycles(budget_agent)

    [row] = (await storage.query_audit_entries(AuditQuery(action_types=("budget_warning",)), limit=5)).entries
    assert "Bug fixes only. CRITICAL: checkout-availability-POST /pay: Runs out in 1.2 days" in row.description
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
    assert await _notices(WARNING) == [(WARNING, "Its budget is down to 40.0% left: deploy with care. Roll back the 14:02 deploy.")]


# --- the SLO agent's burn-rate alert -----------------------------------------------------------------


async def test_a_burn_alert_from_the_store_names_the_slo_as_the_screens_do(heuristic_slo_agent, memory_telemetry_store):
    """2% of requests failing all hour against 0.1% allowed: a 20× burn that spends the budget."""
    await seed_operation()
    await save_slo(SloType.AVAILABILITY, 0.999)
    now = datetime.now(timezone.utc)
    for minutes in range(1, 60, 4):
        await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=20, at=now - timedelta(minutes=minutes))

    await heuristic_slo_agent.run_cycle()

    [record] = [n for n in await storage.list_notifications(limit=None) if n.event_type == "slo_alert"]
    assert (record.subject, record.body) == (
        "POST /pay on checkout is burning its availability budget",
        "Burning at 20×, with 0% of its budget left. Severity: critical.",
    )


def _firing(operation: str | None, slo_type: str, *, left: float = 0.62, burn: float | None = 14.4,
            severity: str = "high", threshold: float = 6.0) -> dict[str, object]:
    """An SLO on checkout as the SLO agent's observe() gives it, with a burn row firing."""
    return {
        "slo_id": str(uuid.uuid4()), "slo_name": f"{SERVICE}-{slo_type}-{operation or SERVICE}", "service": SERVICE,
        "operation": operation, "slo_type": slo_type, "budget_remaining": left, "burn_rate": burn,
        "burn_alerts": [{
            "severity": severity, "threshold": threshold, "long_window_hours": 6, "short_window_minutes": 30,
            "long_burn_rate": threshold + 1, "short_burn_rate": threshold + 1,
        }],
    }


async def _alerted(agent, budgets: list[dict[str, object]]) -> tuple[str, str]:
    await agent.act_on_decided(await agent._decide_burn_rate_alerts(budgets))
    [record] = await storage.list_notifications(limit=None)
    return record.subject, record.body


@pytest.mark.parametrize(("budgets", "title", "body"), [
    (
        [_firing("POST /pay", "availability")],
        "POST /pay on checkout is burning its availability budget",
        "Burning at 14×, with 62.0% of its budget left. Severity: high.",
    ),
    (
        [_firing("GET /cart", "latency", left=0.315, burn=7.24, severity="medium", threshold=3.0)],
        "GET /cart on checkout is burning its latency budget",
        "Burning at 7.2×, with 31.5% of its budget left. Severity: medium.",
    ),
    (
        [_firing(None, "availability")],
        "checkout is burning its availability budget",
        "Burning at 14×, with 62.0% of its budget left. Severity: high.",
    ),
    (
        [_firing(SERVICE, "availability")],  # an operation named as its service is the whole service
        "checkout is burning its availability budget",
        "Burning at 14×, with 62.0% of its budget left. Severity: high.",
    ),
    (
        [_firing("POST /pay", "availability", burn=None)],  # a longer window fired on an hour with no requests
        "POST /pay on checkout is burning its availability budget",
        "62.0% of its budget left, with no requests in the last hour. Severity: high.",
    ),
], ids=["availability on an operation", "latency on an operation", "the whole service", "operation named as the service", "no requests"])
async def test_one_slo_burning(budgets, title, body, heuristic_slo_agent):
    assert await _alerted(heuristic_slo_agent, budgets) == (title, body)


@pytest.mark.parametrize(("burn", "shown"), [(1.0, "1×"), (1.5, "1.5×"), (0.0, "0×")])
async def test_an_alerts_burn_reads_as_the_screens_show_it(burn, shown, heuristic_slo_agent):
    """A longer window can fire on an hour that burned slower, or burned none of the budget."""
    budgets = [_firing("POST /pay", "availability", burn=burn, severity="medium", threshold=3.0)]

    assert await _alerted(heuristic_slo_agent, budgets) == (
        "POST /pay on checkout is burning its availability budget",
        f"Burning at {shown}, with 62.0% of its budget left. Severity: medium.",
    )


async def test_two_burning_name_the_worst_and_the_other(heuristic_slo_agent):
    budgets = [_firing("GET /cart", "latency"), _firing("POST /pay", "availability", severity="critical", threshold=14.4)]

    assert await _alerted(heuristic_slo_agent, budgets) == (
        "POST /pay on checkout is burning its availability budget",
        "Burning at 14×, with 62.0% of its budget left. Severity: critical. Also burning: GET /cart latency.",
    )


async def test_three_burning_are_counted_and_the_others_named(heuristic_slo_agent):
    budgets = [
        _firing("POST /pay", "availability", severity="critical", threshold=14.4),
        _firing("GET /cart", "latency"),
        _firing(None, "availability", threshold=3.0),
    ]

    assert await _alerted(heuristic_slo_agent, budgets) == (
        "3 SLOs on checkout are burning their budgets",
        "Burning at 14×, with 62.0% of its budget left. Severity: critical. Also burning: GET /cart latency, checkout availability.",
    )


async def test_past_the_names_listed_the_rest_are_counted(heuristic_slo_agent):
    budgets = [_firing("POST /pay", "availability", severity="critical", threshold=14.4)]
    budgets += [_firing(f"GET /item/{i}", "latency") for i in range(1, 12)]

    title, body = await _alerted(heuristic_slo_agent, budgets)

    names = ", ".join(f"GET /item/{i} latency" for i in range(1, 10))
    assert title == "12 SLOs on checkout are burning their budgets"
    assert body == f"Burning at 14×, with 62.0% of its budget left. Severity: critical. Also burning: {names} and 2 more."


async def test_an_alert_decided_before_its_type_was_carried_reads_it_from_the_slo(heuristic_slo_agent):
    slo = await save_slo(SloType.LATENCY, 300.0)
    action = AgentAction(
        id=str(uuid.uuid4()), agent_id=heuristic_slo_agent.id, action_type="burn_rate_alert", description="d",
        params={"slo_id": slo.id, "slo_name": slo.name, "service": SERVICE, "operation": OPERATION,
                "severity": "medium", "burn_rate": 3.0, "budget_remaining": 0.5},
        tenant_id=get_tenant_id(),
    )

    await execute_burn_rate_alert(heuristic_slo_agent.id, heuristic_slo_agent.memory, action)

    [record] = await storage.list_notifications(limit=None)
    assert record.subject == "POST /pay on checkout is burning its latency budget"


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
        _firing("POST /pay", "availability", severity="critical", threshold=14.4), _firing("GET /cart", "latency"),
    ]))
    await notification_service.stop_background_sends(grace_seconds=5)

    [record] = await storage.list_notifications(limit=None)
    assert (record.channel_type, record.status) == ("slack", "sent")
    assert posted == [{
        "text": "*POST /pay on checkout is burning its availability budget*\n"
                "Burning at 14×, with 62.0% of its budget left. Severity: critical. Also burning: GET /cart latency.",
        "channel": "ops-team",
    }]
