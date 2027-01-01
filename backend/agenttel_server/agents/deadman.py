"""The dead-man check: an agent that runs for a tenant and has had no cycle work for a while is said to a person.

    every minute, on its own task (a scheduler stuck in a cycle doesn't stop it):
      each agent, each tenant whose settings let it run (started, its policy not disabled):
        the last cycle that worked there (agents/breaker.py), or with none since this process started, when the check
        first saw it run there ──▶ older than AGENT_DEADMAN_INTERVALS of its cycle intervals?
          ├─ yes, and its breaker paused it ──▶ nothing more: the pause told a person
          ├─ yes ──▶ silent: a notice, once until a cycle works there, on the bell and every channel that's on
          └─ no, after a notice ──▶ the bell says it works again
      Prometheus, per agent: the tenants it's silent for, and its requests waiting for a person (both across tenants),
      set with AGENT_DEADMAN_INTERVALS=0 too, which turns off only the notice

What a breaker can't see, this does: an agent the scheduler never starts or never reaches, a cycle that never ends,
a scheduler that stopped. A whole process that stops (or an event loop held) stops this too: alert on
``agenttel_agent_last_success_timestamp_seconds`` from outside for that. What it holds is in this process: a
restart starts every tenant's wait again.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

from agenttel_server.agents.breaker import PausedNotice
from agenttel_server.platform import prometheus

if TYPE_CHECKING:
    from agenttel_server.agents.base import BaseAgent

logger = logging.getLogger(__name__)

CHECK_EVERY_SECONDS = 60


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class SilentNotice(PausedNotice):
    """The notice that an agent has gone quiet for a tenant, owed to the bell and every channel until each has
    it, and wanted no more once a cycle works there again."""

    def __init__(self, *, subject: str, body: str, link: str) -> None:
        super().__init__(subject=subject, body=body, link=link)
        self.over = False

    async def still_wanted(self, to: str) -> bool:
        return not self.over


@dataclass
class _Watch:
    """One (agent, tenant) the check watches."""

    since: datetime  # when the check first saw the agent run there
    notice: SilentNotice | None = None  # this episode's, once it's silent
    seen_at: datetime = field(default_factory=_utcnow)


class DeadManCheck:
    """``agents``: the agents to watch, read each pass; ``clock``: the time now, aware (a test passes its own)."""

    def __init__(
        self,
        agents: Callable[[], list[BaseAgent]] | None = None,
        *,
        intervals: int | None = None,
        clock: Callable[[], datetime] = _utcnow,
    ) -> None:
        self._agents = agents
        self._intervals = intervals
        self.clock = clock
        self._watch: dict[tuple[str, str], _Watch] = {}
        self._running = False

    @property
    def intervals(self) -> int:
        if self._intervals is not None:
            return self._intervals
        from agenttel_server.config import settings

        return settings.agent_deadman_intervals

    def agents(self) -> list[BaseAgent]:
        if self._agents is not None:
            return self._agents()
        from agenttel_server.agents.registry import agent_registry

        return [a for info in agent_registry.list_all() if (a := agent_registry.get(info.id)) is not None]

    async def run(self) -> None:
        """Check every minute until stopped. A pass that fails is logged; the next one tries again."""
        self._running = True
        while self._running:
            try:
                await self.check()
            except Exception:
                logger.warning("The dead-man check failed; trying again in a minute", exc_info=True)
            await asyncio.sleep(CHECK_EVERY_SECONDS)

    def stop(self) -> None:
        self._running = False

    async def check(self, tenant_ids: list[str] | None = None) -> list[tuple[str, str]]:
        """One pass. Returns the (agent, tenant) pairs that are silent now (told or not). With no intervals (0) none
        is, and no one is told, but Prometheus still has each agent's requests waiting, and 0 silent tenants."""
        from agenttel_server.platform.context import set_tenant_id

        watching = self.intervals > 0
        if tenant_ids is None:
            tenant_ids = await _tenant_ids()
        now = self.clock()
        agents = self.agents()
        silent: list[tuple[str, str]] = []
        waiting: dict[str, int] = {agent.id: 0 for agent in agents}
        for tenant_id in tenant_ids:
            set_tenant_id(tenant_id)
            for agent_id, count in (await _pending_by_agent()).items():
                if agent_id in waiting:
                    waiting[agent_id] += count
            if not watching:
                continue
            for agent in agents:
                if await self._check_one(agent, tenant_id, now):
                    silent.append((agent.id, tenant_id))
        for gone in [key for key, watch in self._watch.items() if watch.seen_at < now]:
            del self._watch[gone]  # stopped, disabled or gone: a later run waits from then
        for agent in agents:
            prometheus.AGENT_TENANTS_SILENT.labels(agent.id).set(sum(1 for a, _ in silent if a == agent.id))
            prometheus.AGENT_APPROVALS_PENDING.labels(agent.id).set(waiting[agent.id])
        return silent

    async def _check_one(self, agent: BaseAgent, tenant_id: str, now: datetime) -> bool:
        """Whether ``agent`` is silent for ``tenant_id`` (the current tenant), telling a person once."""
        if not agent.runs_for_tenant:
            return False
        key = (agent.id, tenant_id)
        watch = self._watch.get(key)
        if watch is None:
            watch = self._watch[key] = _Watch(since=now)
        watch.seen_at = now
        interval = timedelta(seconds=agent.config.loop_interval_seconds)
        allowed = interval * self.intervals + agent.breaker.cycle_allowance
        worked = agent.breaker.last_success(tenant_id)
        quiet_since = max(worked, watch.since) if worked is not None else watch.since
        if now - quiet_since <= allowed:
            if watch.notice is not None:
                await self._tell_working(agent, watch)
            return False
        if agent.breaker.is_tripped(tenant_id):  # paused: the pause told a person
            return True
        if watch.notice is None or not watch.notice.reached_anyone:
            await self._tell_silent(agent, watch, quiet_since, worked is not None)
        return True

    async def _tell_silent(self, agent: BaseAgent, watch: _Watch, quiet_since: datetime, ever: bool) -> None:
        from agenttel_server.platform.notifications import notification_service

        since = quiet_since.strftime("%H:%M UTC")
        subject = f"{agent.name} hasn't finished a cycle since {since}"
        body = (
            f"{agent.name} should run every {agent.config.loop_interval_seconds} seconds, and "
            f"{'no cycle has worked' if ever else 'no cycle has worked since the server started'} for "
            f"{self.intervals} of them, without failing: nothing it would notice or decide meanwhile happens. "
            "The server log says what it's doing."
        )
        if watch.notice is None:
            watch.notice = SilentNotice(subject=subject, body=body, link=f"/agents/{agent.id}")
        logger.warning("Agent %s has had no cycle work for tenant since %s", agent.id, quiet_since.isoformat())
        try:
            await notification_service.send_alert(
                watch.notice, recipient="ops-team", event_type="agent_error", every_channel=True,
            )
        except Exception:
            logger.warning("Couldn't tell anyone that agent %s is silent", agent.id, exc_info=True)

    async def _tell_working(self, agent: BaseAgent, watch: _Watch) -> None:
        from agenttel_server.platform.notifications import notification_service

        told = watch.notice is not None and watch.notice.reached_anyone
        if watch.notice is not None:
            watch.notice.over = True
        watch.notice = None
        if not told:
            return
        try:
            await notification_service.send(
                "in_app", "ops-team", f"{agent.name} is finishing cycles again",
                f"A cycle of {agent.name} worked, so it runs on its schedule again.",
                event_type="agent_error", severity="info", link=f"/agents/{agent.id}",
            )
        except Exception:
            logger.warning("Couldn't say that agent %s works again", agent.id, exc_info=True)


async def _tenant_ids() -> list[str]:
    from agenttel_server.data.storage import storage

    try:
        return await storage.list_active_tenant_ids() or ["default"]
    except Exception:
        logger.debug("The dead-man check couldn't list tenants; checking the default one", exc_info=True)
        return ["default"]


async def _pending_by_agent() -> dict[str, int]:
    from agenttel_server.platform.approval import pending_by_agent

    try:
        return await pending_by_agent()
    except Exception:
        logger.debug("The dead-man check couldn't count waiting requests", exc_info=True)
        return {}


# Singleton
deadman_check = DeadManCheck()
