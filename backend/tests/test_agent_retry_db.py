"""An agent's retry records (platform/retry.py) in its real memory, and the notice about one through the real
notification service, in the database.

The rules themselves need no database: test_agent_retry.py.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from agenttel_server.agents.memory import AgentMemory
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentAction
from agenttel_server.models.notification import NotificationChannel
from agenttel_server.platform import retry
from agenttel_server.platform.actions import DENIED_RESULT
from agenttel_server.platform.context import set_tenant_id
from agenttel_server.platform.notifications import notification_service

NOW = datetime(2026, 3, 4, 9, 15, tzinfo=timezone.utc)


def _refused(tenant_id: str) -> AgentAction:
    return AgentAction(
        id=uuid.uuid4().hex, agent_id="slo-agent", action_type="slo_risk_warning", description=f"At risk in {tenant_id}",
        tenant_id=tenant_id, status="denied", result=DENIED_RESULT,
    )


async def test_each_tenants_records_are_its_own_and_survive_a_restart(isolated_test_tenant):
    agent_id = f"test-agent-{uuid.uuid4().hex[:8]}"
    first, second = (f"test_{uuid.uuid4().hex[:8]}" for _ in range(2))
    memory = AgentMemory(agent_id)

    set_tenant_id(first)
    await memory.ensure_loaded()
    of_first = retry.after_refusal(None, _refused(first), NOW)
    await retry.save(memory, "risk:checkout", of_first)

    set_tenant_id(second)
    await memory.ensure_loaded()
    assert await retry.load(memory, "risk:checkout") is None
    of_second = retry.after_refusal(None, _refused(second), NOW + timedelta(minutes=5))
    await retry.save(memory, "risk:checkout", of_second)

    after_restart = AgentMemory(agent_id)
    await after_restart.load()
    assert await retry.load(after_restart, "risk:checkout") == of_second
    set_tenant_id(first)
    assert await retry.load(after_restart, "risk:checkout") == of_first

    await retry.clear(after_restart, "risk:checkout")
    assert await retry.load(after_restart, "risk:checkout") is None
    set_tenant_id(second)
    assert await retry.load(after_restart, "risk:checkout") == of_second


async def _refused_since_now(memory: AgentMemory, tenant_id: str) -> retry.RetryRecord:
    record = retry.after_refusal(None, _refused(tenant_id), NOW)
    await retry.save(memory, "risk:checkout", record)
    return record


async def test_the_notice_reaches_the_bell_once_and_no_channel(isolated_test_tenant):
    await storage.save_channel(NotificationChannel(
        id=uuid.uuid4().hex, channel_type="webhook", name="Hook", config={"url": "https://hooks.example.com/x"}, enabled=True,
    ))
    memory = AgentMemory("slo-agent")
    await memory.ensure_loaded()
    record = await _refused_since_now(memory, isolated_test_tenant)
    at = NOW + timedelta(hours=24)

    told = await retry.tell_if_refused_too_long(memory, "risk:checkout", record, at, agent_id="slo-agent")
    await retry.tell_if_refused_too_long(memory, "risk:checkout", told, at + timedelta(hours=1), agent_id="slo-agent")

    [notice] = await storage.list_notifications()
    assert (notice.channel_type, notice.severity, notice.event_type) == ("in_app", "medium", "agent_action")
    assert notice.link == "/agents/slo-agent"
    assert notice.subject.endswith(" has had an action refused for 24 hours")
    assert notice.body == (
        "It has tried to warn that an SLO is at risk since 4 Mar 2026, 09:15 UTC. Each try was over the policy's "
        "hourly cap. It keeps trying once an hour. To let it through, raise the cap in AGENT_ACTION_CAPS."
    )
    after_restart = AgentMemory("slo-agent")
    await after_restart.load()
    assert (await retry.load(after_restart, "risk:checkout")).told_at == at


async def test_a_notice_whose_record_is_cleared_on_the_way_isnt_sent(isolated_test_tenant):
    memory = AgentMemory("slo-agent")
    await memory.ensure_loaded()
    record = await _refused_since_now(memory, isolated_test_tenant)
    notice = retry.RefusedTooLongNotice(memory, "risk:checkout", record, agent_id="slo-agent")
    assert await notice.still_wanted("in_app")
    await retry.clear(memory, "risk:checkout")
    assert not await notice.still_wanted("in_app")
    await notification_service.send_alert(notice, recipient="ops-team", event_type="agent_action")
    assert await storage.list_notifications() == []
