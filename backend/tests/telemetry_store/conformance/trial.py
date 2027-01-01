"""One plugin's agents at work in the test's tenant, and what a person saw of it.

    a turn = each agent's cycle, its audit rows, the approvals' sweep, and every send it set off, ended
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import datetime, timedelta

from httpx import AsyncClient

from agenttel_server.agents.base import BaseAgent
from agenttel_server.agents.registry import agent_registry
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentAction, AgentStatus
from agenttel_server.models.audit import AuditEntry
from agenttel_server.models.notification import NotificationRecord
from agenttel_server.platform import approval_delivery
from agenttel_server.platform.notifications import goes_to_channels
from tests.kit.receivers import Receivers
from tests.telemetry_store.conformance.plugins import Plugin

# The Error Budget agent acts on a budget that stays red for two cycles; one more shows nothing is repeated.
TURNS = 3


class Trial:
    def __init__(self, plugin: Plugin, receivers: Receivers, client: AsyncClient) -> None:
        self.plugin, self.receivers = plugin, receivers
        self._client = client
        self._were: dict[str, BaseAgent | None] = {}
        self.actions: list[AgentAction] = []
        self.agents: list[BaseAgent] = []
        self._start()

    def _start(self) -> None:
        self.agents = [build(None) for build in self.plugin.agents]
        for agent in self.agents:
            agent.status = AgentStatus.RUNNING
            self._were.setdefault(agent.id, agent_registry.get(agent.id))
            agent_registry.register(agent)

    async def restart(self) -> None:
        """The server again: new agents, which know what was saved. What a module keeps outlives this, as it
        wouldn't a real restart."""
        self._start()
        for agent in self.agents:
            memory = getattr(agent, "memory", None)
            if memory is not None:
                await memory.load()

    def end(self) -> None:
        for agent_id, was in self._were.items():
            if was is None:
                agent_registry.unregister(agent_id)
            else:
                agent_registry.register(was)

    async def turns(self, count: int = TURNS) -> None:
        for _ in range(count):
            for agent in self.agents:
                done = await agent.run_cycle()
                assert agent.consecutive_failures == 0, f"{agent.id}'s cycle failed"
                # A cycle goes on past an action that raises: only its log says so, or its status if the run caught it.
                raised = [entry.message for entry in agent.get_logs() if re.fullmatch(r"Action .+ failed", entry.message)]
                assert raised == [], f"{agent.id}'s action raised"
                failed = [(action.action_type, action.result) for action in done if action.status == "failed"]
                assert failed == [], f"{agent.id}'s action failed"
                await agent.audit_actions(done)
                self.actions += done
            await approval_delivery.send_owed()
            await self.receivers.settled()

    async def rows(self) -> list[AuditEntry]:
        return [row for agent in self.agents for row in await storage.list_audit_entries(agent_id=agent.id, limit=500)]

    async def bell(self) -> list[NotificationRecord]:
        return [one for one in await storage.list_notifications(limit=None) if one.channel_type == "in_app"]

    async def alerts(self) -> list[str]:
        """The critical and high alerts the bell has, by what they say."""
        return [one.subject for one in await self.bell() if goes_to_channels(one.severity)]

    async def shown(self) -> dict[str, object]:
        """Everything the agents did, sent and show, as the API and the database give it out."""
        slos = {slo.id: slo for slo in await storage.list_slos()}
        shown: dict[str, object] = {
            "actions": [action.model_dump(mode="json") for action in self.actions],
            "audit rows": [row.model_dump(mode="json") for row in await self.rows()],
            "notices": [one.model_dump(mode="json") for one in await storage.list_notifications(limit=None)],
            "budgets": [
                {**budget.model_dump(mode="json"), "service": slos[slo_id].service_name, "operation": slos[slo_id].operation_name}
                for slo_id, budget in (await storage.get_all_slo_budgets()).items()
            ],
            "findings": await self._get("/api/agents/insights"),
        }
        for service in await storage.list_services():
            shown[f"findings on {service.name}"] = await self._get("/api/agents/insights", service=service.name)
        for agent in self.agents:
            shown[f"{agent.id} insights"] = await self._get(f"/api/agents/{agent.id}/insights")
            shown[f"{agent.id} log"] = await self._get(f"/api/agents/{agent.id}/logs")
        return shown

    async def _get(self, url: str, **params: str) -> object:
        response = await self._client.get(url, params=params)
        assert response.status_code == 200, f"GET {url}: {response.status_code}"
        return response.json()["data"]


# --- reading what's shown ----------------------------------------------------------------------------------


def nodes(shown: object) -> Iterator[dict]:
    """Every object in it, however deep."""
    if isinstance(shown, dict):
        yield shown
    for value in shown.values() if isinstance(shown, dict) else shown if isinstance(shown, list) else ():
        yield from nodes(value)


def texts(shown: object) -> Iterator[str]:
    if isinstance(shown, str):
        yield shown
    for value in shown.values() if isinstance(shown, dict) else shown if isinstance(shown, list) else ():
        yield from texts(value)


# What a trend's point covers, from its timestamp: 5 minutes, but for the trends of these names, whose points are hours.
POINT = timedelta(minutes=5)
HOURLY = {"burn_sparklines"}


def _points(shown: object, length: timedelta = POINT) -> Iterator[tuple[dict, timedelta]]:
    """Every object in it, with what it covers if it's a trend's point."""
    if isinstance(shown, dict):
        yield shown, length
        for name, value in shown.items():
            yield from _points(value, timedelta(hours=1) if name in HOURLY else length)
    elif isinstance(shown, list):
        for value in shown:
            yield from _points(value, length)


def _covers(node: dict, length: timedelta) -> tuple[datetime, datetime] | None:
    """The time a piece or a trend's point is for."""
    start, end = _time(node.get("start")), _time(node.get("end"))
    if start is not None and end is not None:
        return start, end
    at = _time(node.get("timestamp"))
    return None if at is None else (at, at + length)


def trends_across(shown: object, over: tuple[datetime, datetime]) -> list[str]:
    """The trends shown, by name, that reach across a whole point's time of ``over``: from their first point to
    their last, there's room inside ``over`` for one of theirs. Had one a point there, ``figures`` would see it."""
    first, last = over
    found: list[str] = []

    def walk(value: object, name: str, length: timedelta) -> None:
        if isinstance(value, dict):
            for key, inner in value.items():
                walk(inner, key, timedelta(hours=1) if key in HOURLY else length)
        elif isinstance(value, list):
            times = [one for one in (_covers(item, length) for item in value if isinstance(item, dict)) if one is not None]
            if times and min(last, max(end for _, end in times)) - max(first, min(start for start, _ in times)) >= min(
                end - start for start, end in times
            ):
                found.append(name)
            for item in value:
                walk(item, name, length)

    walk(shown, "", POINT)
    return found


def _time(value: object) -> datetime | None:
    try:
        at = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return at if at is not None and at.tzinfo is not None else None


def figures(shown: object, over: tuple[datetime, datetime], now: datetime) -> list[tuple[str, object]]:
    """The SLIs and burn rates shown for a time wholly inside ``over``, by name.

        {"start", "end", ...}                       a piece of time: its sli, burn_rate and error_rate
        {"timestamp", ...}                          a trend's point (_points): the same
        {"short_window_minutes": 5, ...}            an alert row's windows, which end now
    """
    first, last = over
    found: list[tuple[str, object]] = []
    for node, length in _points(shown):
        start, end = _time(node.get("start")), _time(node.get("end"))
        at = _time(node.get("timestamp"))
        piece = start is not None and end is not None and first <= start and end <= last
        if piece or (at is not None and first <= at and at + length <= last):
            found += [(name, node[name]) for name in ("sli", "burn_rate", "error_rate") if name in node]
        for minutes, rate in (("short_window_minutes", "short_burn_rate"), ("long_window_minutes", "long_burn_rate")):
            if rate in node and isinstance(node.get(minutes), (int, float)) and first <= now - timedelta(minutes=node[minutes]) and now <= last:
                found.append((rate, node[rate]))
    return found


BUDGETS = ("budget_remaining", "min_budget_remaining", "avg_budget_remaining", "sli", "max_burn_rate")


def budgets(shown: object) -> list[tuple[str, object]]:
    """Every budget shown, and the SLI and burn rate beside it, as of now, by name. One said to have no data
    (``has_data`` False) shows none, whatever else its record holds."""
    return [
        (name, None if node.get("has_data") is False else node[name])
        for node in nodes(shown) if any(name in node for name in BUDGETS[:3]) for name in BUDGETS if name in node
    ]
