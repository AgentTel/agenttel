"""The stand-in receivers see what the app sends: a critical burn alert, through the real ``send_alert``."""

from __future__ import annotations

import asyncio

from agenttel_server.agents.slo.agent import SloAgent
from tests.kit.receivers import Receivers, add_channel, receivers  # noqa: F401 - receivers is a fixture
from tests.test_alerts_reach_every_channel import _budget, agent  # noqa: F401 - agent is a fixture


async def _alert(agent: SloAgent) -> None:  # noqa: F811
    """One critical alert, decided and sent as a cycle does; its sends go on in the background."""
    await agent.act_on_decided(await agent._decide_burn_rate_alerts([_budget()]))


async def _until_got(receivers: Receivers, count: int) -> None:  # noqa: F811
    for _ in range(250):
        if len(receivers.got) >= count:
            return
        await asyncio.sleep(0.02)


async def test_a_critical_alert_reaches_every_channel_thats_on_once(agent, receivers):  # noqa: F811
    channels = [await add_channel(channel_type) for channel_type in ("slack", "webhook", "email")]
    off = await add_channel("webhook", enabled=False)

    await _alert(agent)
    await receivers.settled()

    assert receivers.copies() == dict.fromkeys(sorted(channels), 1)
    assert off not in receivers.tried


async def test_a_channel_thats_down_is_tried_and_gets_nothing(agent, receivers):  # noqa: F811
    slack, webhook, email = [await add_channel(channel_type) for channel_type in ("slack", "webhook", "email")]
    receivers.down.add(webhook)

    await _alert(agent)
    await receivers.settled()

    assert sorted(receivers.tried) == sorted([slack, webhook, email])
    assert receivers.copies() == {email: 1, slack: 1}


async def test_a_held_channel_doesnt_hold_the_others(agent, receivers):  # noqa: F811
    slack, webhook, email = [await add_channel(channel_type) for channel_type in ("slack", "webhook", "email")]
    receivers.held[slack] = asyncio.Event()

    await _alert(agent)
    await _until_got(receivers, 2)
    assert receivers.copies() == {email: 1, webhook: 1}

    receivers.held[slack].set()
    await receivers.settled()
    assert receivers.copies() == {email: 1, slack: 1, webhook: 1}
