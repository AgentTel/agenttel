"""A deploy event the Error Budget agent is given twice lists the deploy once.

The event bus delivers at least once, and each listed deploy makes a correlation of its own (and a row
in the API), so the agent skips a deploy whose service, version and time it has already listed.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from agenttel_server.agents.error_budget.agent import ErrorBudgetAgent
from agenttel_server.models.events import AgentEvent, EventType


def _deploy(data: dict, at: datetime) -> AgentEvent:
    return AgentEvent(event_type=EventType.DEPLOY_DETECTED, source_agent="ingestion-pipeline", data=data, timestamp=at)


async def test_the_same_deploy_event_twice_is_listed_once_with_the_events_time():
    agent = ErrorBudgetAgent()
    await agent.memory.set("deploy_events", [])
    at = datetime.now(timezone.utc) - timedelta(minutes=3)
    event = _deploy({"service": "checkout", "version": "1.4.0"}, at)

    await agent._on_deploy_detected(event)
    await agent._on_deploy_detected(event)

    assert agent.memory.get("deploy_events") == [
        {"service": "checkout", "version": "1.4.0", "timestamp": at.isoformat()},
    ]


async def test_a_deploy_with_its_own_time_is_listed_once_and_another_version_or_time_again():
    agent = ErrorBudgetAgent()
    await agent.memory.set("deploy_events", [])
    deployed = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    later = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    seen_at = datetime.now(timezone.utc)

    for data in (
        {"service": "checkout", "version": "1.4.0", "timestamp": deployed},
        {"service": "checkout", "version": "1.4.0", "timestamp": deployed},  # the same, handled again
        {"service": "checkout", "version": "1.4.1", "timestamp": deployed},
        {"service": "checkout", "version": "1.4.0", "timestamp": later},  # deployed again
        {"service": "payments", "version": "1.4.0", "timestamp": deployed},
    ):
        await agent._on_deploy_detected(_deploy(data, seen_at))

    assert [(d["service"], d["version"], d["timestamp"]) for d in agent.memory.get("deploy_events")] == [
        ("checkout", "1.4.0", deployed),
        ("checkout", "1.4.1", deployed),
        ("checkout", "1.4.0", later),
        ("payments", "1.4.0", deployed),
    ]
