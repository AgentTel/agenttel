"""A custom agent rule whose action type no list decides is refused, and not in silence.

    config loads ──▶ _parse_rule: the type isn't registered ──▶ one WARNING naming the agent, the rule and the type
    the rule fires ──▶ gate_action ──▶ policy step 1c: DENY ──▶ one denied row; no alert event, no notification

Deny-by-default stays: a type nobody registered never runs. What changes is that the person who wrote the
rule learns of it when the config loads, not from a critical alert that never arrives.
"""

from __future__ import annotations

import logging
import uuid

from agenttel_server.agents.custom.agent import CustomAgent
from agenttel_server.agents.scheduler import AgentScheduler
from agenttel_server.models.agent import AgentConfig, AgentStatus
from agenttel_server.platform.actions import DENIED_RESULT
from agenttel_server.platform.audit import audit_logger
from agenttel_server.platform.policy import is_registered

UNREGISTERED = "rotate_keys"  # no core list and no plugin decides it


def _agent(action_type: str) -> CustomAgent:
    return CustomAgent({
        "agent_id": f"custom-{uuid.uuid4().hex[:6]}",
        "rules": [{
            "name": "Key age", "metric": "error_rate", "condition": "gt", "threshold": 0.05,
            "severity": "critical", "action_type": action_type,
        }],
    })


async def fire_the_rule(agent: CustomAgent, monkeypatch) -> list:
    """One cycle of ``agent`` in which its one rule is breached, through its own decide() and act()."""
    published: list[str] = []
    notified: list[str] = []
    rule = agent._rules[0]

    async def observe():
        return {"seen": 1}

    async def reason(observations):
        return {"violations": [{
            "rule_name": rule["name"], "service": "payments", "operation": "POST /pay", "metric": "error_rate",
            "value": 0.2, "condition": "gt", "threshold": rule["threshold"], "severity": rule["severity"],
            "action_type": rule["action_type"], "cooldown_minutes": 5,
        }]}

    async def publish(event_type, *args, **kwargs):
        published.append(event_type)

    async def send_notifications(action):
        notified.append(action.id)

    monkeypatch.setattr(agent, "observe", observe)
    monkeypatch.setattr(agent, "reason", reason)
    monkeypatch.setattr(agent, "_send_notifications", send_notifications)
    monkeypatch.setattr("agenttel_server.agents.custom.agent.event_bus.publish", publish)
    agent.status = AgentStatus.RUNNING
    agent.config = AgentConfig(policy="auto-approve")

    actions = await agent.run_cycle()
    await AgentScheduler._record_actions(agent, actions)
    assert "custom_agent_alert" not in published
    assert not notified
    return actions


def test_a_rule_naming_an_unregistered_type_warns_when_its_config_loads(caplog):
    assert not is_registered(UNREGISTERED)

    with caplog.at_level(logging.WARNING, logger="agenttel_server.agents.custom.agent"):
        agent = _agent(UNREGISTERED)

    [warning] = [r for r in caplog.records if UNREGISTERED in r.getMessage()]
    assert warning.levelno == logging.WARNING
    message = warning.getMessage()
    for part in (agent.id, "Key age", "isn't registered", "refused", "A plugin must register", "alert_oncall"):
        assert part in message, part
    assert agent._rules[0]["action_type"] == UNREGISTERED  # kept: the policy refuses it, the rule stays readable


def test_a_rule_naming_a_registered_type_loads_without_a_warning(caplog):
    with caplog.at_level(logging.WARNING, logger="agenttel_server.agents.custom.agent"):
        _agent("alert_oncall")

    assert not [r for r in caplog.records if "isn't registered" in r.getMessage()]


async def test_each_firing_of_the_rule_is_refused_with_its_denied_row(monkeypatch):
    agent = _agent(UNREGISTERED)

    [action] = await fire_the_rule(agent, monkeypatch)

    assert action.status == "denied"
    [row] = await audit_logger.list_entries(agent_id=agent.id)
    assert (row.action_type, row.status) == (UNREGISTERED, "denied")
    assert action.result == DENIED_RESULT
