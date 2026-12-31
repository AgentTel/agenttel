"""A budget that runs low with nothing burning reaches every channel that's on, from traffic in each store.

    an hour at 1000 requests a minute, ending now ── 50 failed requests 26 hours ago ──▶ about 17% of a 99.9%
    SLO's budget left, and no burn alert to say so ──▶ the Error Budget agent's high warning: the bell once, each
                                                       Slack, webhook and email channel once, one that's off nothing
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from agenttel_server.data.storage import storage
from agenttel_server.models.slo import SloType
from agenttel_server.platform.telemetry_store.series import MINUTE, floor_to
from tests.kit.receivers import add_channel, receivers  # noqa: F401 - receivers is a fixture
from tests.kit.stores import each_store  # noqa: F401 - each_store is a fixture
from tests.sli_traffic import (
    OPERATION,
    SERVICE,
    save_slo,
    seed_operation,
    write_history,
    write_traffic,
)
from tests.test_budget_warnings_reach_channels import agent  # noqa: F401 - agent is a fixture


async def test_a_low_budget_with_nothing_burning_reaches_the_bell_and_every_channel_once(agent, each_store, receivers):  # noqa: F811
    end = floor_to(datetime.now(timezone.utc), MINUTE)
    await seed_operation(history=False)
    await write_history(each_store)
    for minutes in range(1, 61):
        await write_traffic(each_store, SERVICE, OPERATION, requests=1000, at=end - minutes * MINUTE)
    for minutes in range(10):
        await write_traffic(each_store, SERVICE, OPERATION, requests=5, errors=5, at=end - timedelta(hours=26) - minutes * MINUTE)
    await save_slo(SloType.AVAILABILITY, 0.999)
    channels = [await add_channel(channel_type) for channel_type in ("slack", "webhook", "email")]
    off = await add_channel("webhook", enabled=False)

    for _ in range(4):
        await agent.run_cycle()
        await receivers.settled()

    [bell] = [n for n in await storage.list_notifications(limit=None) if n.channel_type == "in_app"]
    assert (bell.subject, bell.severity) == ("Budget warning on checkout", "high")
    assert bell.body.startswith("Its budget is down to 16.7% left")
    assert receivers.copies() == dict.fromkeys(sorted(channels), 1)
    assert {subject for _, subject, _ in receivers.got} == {bell.subject}
    assert off not in receivers.tried
