"""An Error Budget warning that needs action reaches every channel the tenant has on, and the bell.

    high, critical ──▶ the bell, then each channel on its own, once
    medium, low ─────▶ the bell only

    a channel that missed it ──▶ sent it again at a later cycle, alone, also after a restart; still one warning in
                                 the audit log and the bell (test_budget_warning_delivery.py: until when)

Nothing here leaves the process: every receiver is stood in for (``tests/kit/receivers.py``).
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from ulid import ULID

from agenttel_server.agents.error_budget import agent as budget_agent_module
from agenttel_server.agents.error_budget.agent import ErrorBudgetAgent
from agenttel_server.core.audit import audit_logger
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentAction, AgentConfig, AgentStatus
from agenttel_server.models.slo import SloBudget, SloDefinition, SloType
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.notifications import notification_service
from tests.kit.receivers import add_channel, receivers  # noqa: F401 - receivers is a fixture
from tests.sli_traffic import restarted

TITLE = "Budget warning on checkout"
LINK = "/agents/error-budget-agent"
ORANGE, YELLOW, GREEN, RED = 0.22, 0.40, 0.80, 0.03


@pytest.fixture
def agent(monkeypatch) -> ErrorBudgetAgent:
    """The Error Budget agent on its own rules."""
    def no_llm(*_a, **_k):
        raise RuntimeError("no LLM in this test")

    monkeypatch.setattr(budget_agent_module, "get_provider_for_scope", no_llm)
    agent = ErrorBudgetAgent()
    agent.status, agent.config = AgentStatus.RUNNING, AgentConfig(policy="auto-approve")
    return agent


@pytest.fixture
async def checkout() -> SloDefinition:
    slo = SloDefinition(
        id=str(uuid.uuid4()), name="checkout-availability", service_name="checkout", operation_name="POST /pay",
        slo_type=SloType.AVAILABILITY, target=0.999,
    )
    await storage.save_slo(slo)
    return slo


async def _cycles(agent: ErrorBudgetAgent, slo: SloDefinition, *left: float) -> list[AgentAction]:
    """A cycle at each budget left, its sends ended. What the agent did."""
    done: list[AgentAction] = []
    for one in left:
        await storage.save_slo_budget(SloBudget(slo_id=slo.id, budget_remaining=one, burn_rate=0.0))
        done += await agent.run_cycle()
        await notification_service.stop_background_sends(grace_seconds=5)
    return done


async def _warn(agent: ErrorBudgetAgent, severity: str, zone: str = "orange") -> None:
    """A warning this bad, through the gate as a cycle takes it: the agent's own are high or medium."""
    await agent.act_on_decided([AgentAction(
        id=str(ULID()), agent_id=agent.id, action_type="budget_warning", description="low", tenant_id=get_tenant_id(),
        params={"service": "checkout", "zone": zone, "severity": severity, "budget_remaining": 0.22},
    )])
    await notification_service.stop_background_sends(grace_seconds=5)


async def _bell() -> list[str]:
    return [n.body for n in await storage.list_notifications(limit=None) if n.channel_type == "in_app"]


async def _rows() -> int:
    return len([r for r in await audit_logger.list_entries(agent_id="error-budget-agent") if r.action_type == "budget_warning"])


# --- who gets it --------------------------------------------------------------------------------


@pytest.mark.parametrize("severity", ["high", "critical"])
async def test_a_warning_that_needs_action_reaches_every_channel_and_the_bell(agent, receivers, severity):  # noqa: F811
    channels = [await add_channel(kind) for kind in ("slack", "webhook", "webhook", "email")]
    off = await add_channel("slack", enabled=False)

    await _warn(agent, severity)

    assert receivers.copies() == dict.fromkeys(sorted(channels), 1)
    assert {subject for _, subject, _ in receivers.got} == {TITLE}
    assert off not in receivers.tried
    sent = [(n.channel_type, n.severity, n.status) for n in await storage.list_notifications(limit=None)]
    assert sorted(sent) == [(kind, severity, "sent") for kind in ("email", "in_app", "slack", "webhook", "webhook")]


@pytest.mark.parametrize("severity", ["medium", "low"])
async def test_a_milder_warning_stays_in_the_bell(agent, receivers, severity):  # noqa: F811
    for kind in ("slack", "webhook", "email"):
        await add_channel(kind)

    await _warn(agent, severity)

    assert receivers.tried == []
    assert [(n.channel_type, n.severity) for n in await storage.list_notifications(limit=None)] == [("in_app", severity)]


@pytest.mark.parametrize(("zone", "left", "severity", "body"), [
    ("yellow", YELLOW, "medium", "Its budget is down to 40.0% left: deploy with care."),
    ("orange", ORANGE, "high", "Its budget is down to 22.0% left: deploy fixes only."),
    ("red", RED, "high", "Its budget is down to 3.0% left: hold deploys. Consider rolling back checkout v1.2.3."),
    ("green", GREEN, "high", "Its budget is down to 80.0% left. Consider rolling back checkout v1.2.3."),
], ids=["yellow", "orange", "a deploy in red", "a deploy in green"])
async def test_the_bells_row_in_each_zone(agent, receivers, checkout, zone, left, severity, body):  # noqa: F811
    await add_channel("slack")
    if zone in ("yellow", "orange"):
        await _cycles(agent, checkout, left, left)
    else:
        await agent.act_on_decided(await agent.decide(_deploy_burned(zone, left)))

    [row] = [n for n in await storage.list_notifications(limit=None) if n.channel_type == "in_app"]
    assert (row.subject, row.body, row.severity, row.link) == (TITLE, body, severity, LINK)
    assert (row.event_type, row.recipient, row.status) == ("slo_alert", "ops-team", "sent")


def _deploy_burned(zone: str, left: float) -> dict[str, object]:
    """The agent's analysis when checkout v1.2.3 looks like the cause of a burn."""
    return {
        "service_assessments": [], "reallocation_recommendations": [], "active_freezes": [], "forecasts": {}, "trends": {},
        "service_zones": {"checkout": {"zone": zone, "budget_remaining": left}},
        "deploy_correlations": [{
            "deploy_service": "checkout", "deploy_version": "1.2.3", "deployed_at": "2026-01-01T00:00:00+00:00",
            "burn_rate_before": 0.5, "burn_rate_after": 4.0, "burn_rate_change": 3.5, "is_likely_cause": True,
            "correlation_confidence": 0.85,
        }],
        "incident_correlations": [], "overall_summary": "",
    }


async def test_a_warning_that_stands_isnt_sent_again(agent, receivers, checkout):  # noqa: F811
    slack = await add_channel("slack")

    await _cycles(agent, checkout, *[ORANGE] * 6)

    assert receivers.copies() == {slack: 1} and receivers.tried == [slack]
    assert len(await _bell()) == 1 and await _rows() == 1


# --- one that missed it -------------------------------------------------------------------------


async def test_a_channel_that_was_down_gets_it_after_a_restart_and_nobody_gets_a_second(agent, receivers, checkout):  # noqa: F811
    slack, webhook, email = [await add_channel(kind) for kind in ("slack", "webhook", "email")]
    receivers.down.add(webhook)
    await _cycles(agent, checkout, ORANGE, ORANGE)
    assert receivers.copies() == {email: 1, slack: 1}

    agent = restarted(agent)  # only what's in Postgres
    await agent.memory.load()
    receivers.down.clear()
    done = []
    for _ in range(20):  # it waits half the time the warning had been out: milliseconds here
        done += await _cycles(agent, checkout, ORANGE)
        await asyncio.sleep(0.02)

    assert receivers.copies() == {email: 1, slack: 1, webhook: 1}
    assert {body for _, _, body in receivers.got} == {receivers.got[0][2]}
    assert len(await _bell()) == 1
    assert await _rows() == 1 and "budget_warning" not in [action.action_type for action in done]  # the same warning
