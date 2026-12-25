"""The cycle breaker: an agent whose cycles keep failing for a tenant stops for that tenant for a while.

    a cycle fails ──▶ failures in a row + 1 ──▶ fewer than AGENT_BREAKER_FAILURES ──▶ runs again next time
                                           └──▶ that many ──▶ paused for the next wait (1, 5, 15, then 60 min;
                                                              the last repeats), a person told the first time
    the wait is over ──▶ one cycle runs ──▶ it fails ──▶ paused again, for the next wait
                                       └──▶ it works ──▶ closed: the count and the waits start again
    a cycle works ───▶ closed

Each (agent, tenant) has its own: one tenant's broken data doesn't stop another's agent. While it's
open the agent shows as ``error`` on that tenant's agent page (BaseAgent.info), and the scheduler's
next tick runs nothing for it. The person is told once per episode, on the bell and every channel
that's on, as a high alert is; the agent working again is said on the bell. What it holds lives in
this process: a restart starts it closed.

Per agent, across tenants, Prometheus has the last cycle that worked, the most failures in a row and
how many tenants it's paused for (platform/prometheus.py). No tenant labels.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from agenttel_server.platform import prometheus

logger = logging.getLogger(__name__)

DEFAULT_BACKOFF = (timedelta(minutes=1), timedelta(minutes=5), timedelta(minutes=15), timedelta(minutes=60))


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def parse_backoff(text: str) -> tuple[timedelta, ...]:
    """``AGENT_BREAKER_BACKOFF_MINUTES``: comma-separated minutes, each wait in turn. Nothing it can read
    gives the default waits."""
    waits: list[timedelta] = []
    for part in (text or "").split(","):
        try:
            minutes = float(part)
        except ValueError:
            continue
        if minutes > 0:
            waits.append(timedelta(minutes=minutes))
    return tuple(waits) or DEFAULT_BACKOFF


@dataclass
class CycleHealth:
    """One (agent, tenant)'s cycles."""

    consecutive_failures: int = 0
    last_success_at: datetime | None = None
    last_failure_at: datetime | None = None
    paused_until: datetime | None = None
    pauses: int = 0  # pauses in a row: the next one waits backoff[pauses]
    told: bool = False  # a person was told about this episode

    @property
    def tripped(self) -> bool:
        """Failed enough in a row to pause: paused, or due its one cycle to try again."""
        return self.pauses > 0


@dataclass(frozen=True)
class Trip:
    """A failure that paused the agent for a tenant: until when, after how many failures, and whether
    this is the first pause of the episode (the one a person is told about)."""

    paused_until: datetime
    failures: int
    first: bool


class CycleBreaker:
    """The breaker of one agent, for each tenant. ``clock``: the time now, aware (a test passes its own)."""

    def __init__(
        self,
        agent_id: str,
        *,
        threshold: int = 5,
        backoff: Sequence[timedelta] = DEFAULT_BACKOFF,
        clock: Callable[[], datetime] = _utcnow,
    ) -> None:
        self.agent_id = agent_id
        self.threshold = max(1, threshold)
        self.backoff = tuple(backoff) or DEFAULT_BACKOFF
        self.clock = clock
        self._by_tenant: dict[str, CycleHealth] = {}

    def health(self, tenant_id: str) -> CycleHealth:
        return self._by_tenant.setdefault(tenant_id, CycleHealth())

    def is_paused(self, tenant_id: str) -> bool:
        """Whether the agent waits, for this tenant, before trying again."""
        health = self._by_tenant.get(tenant_id)
        return health is not None and health.paused_until is not None and self.clock() < health.paused_until

    def is_tripped(self, tenant_id: str) -> bool:
        health = self._by_tenant.get(tenant_id)
        return health is not None and health.tripped

    def succeeded(self, tenant_id: str) -> bool:
        """A cycle worked: closed. True when it had tripped, so it has just recovered."""
        health = self.health(tenant_id)
        recovered = health.tripped
        health.consecutive_failures = 0
        health.paused_until = None
        health.pauses = 0
        health.told = False
        health.last_success_at = self.clock()
        if recovered:
            logger.info("Agent %s works again for tenant %s", self.agent_id, tenant_id)
        self._export()
        return recovered

    def failed(self, tenant_id: str) -> Trip | None:
        """A cycle failed. The pause it starts, when it's the one that reaches the threshold or the one cycle
        after a pause; None while there are fewer failures in a row than that."""
        health = self.health(tenant_id)
        now = self.clock()
        health.consecutive_failures += 1
        health.last_failure_at = now
        trip: Trip | None = None
        if health.consecutive_failures >= self.threshold:
            wait = self.backoff[min(health.pauses, len(self.backoff) - 1)]
            health.paused_until = now + wait
            health.pauses += 1
            first = not health.told
            health.told = True
            trip = Trip(paused_until=health.paused_until, failures=health.consecutive_failures, first=first)
            logger.error(
                "Agent %s: %d cycles in a row failed for tenant %s; paused for %s",
                self.agent_id, health.consecutive_failures, tenant_id, wait,
            )
        self._export()
        return trip

    def _export(self) -> None:
        """The agent's numbers across tenants, for Prometheus."""
        healths = list(self._by_tenant.values())
        successes = [h.last_success_at for h in healths if h.last_success_at is not None]
        if successes:
            prometheus.AGENT_LAST_SUCCESS.labels(self.agent_id).set(max(successes).timestamp())
        prometheus.AGENT_CONSECUTIVE_FAILURES.labels(self.agent_id).set(
            max((h.consecutive_failures for h in healths), default=0),
        )
        prometheus.AGENT_TENANTS_PAUSED.labels(self.agent_id).set(sum(1 for h in healths if h.tripped))


async def tell_paused(agent_name: str, agent_id: str, trip: Trip) -> None:
    """The one notice of an episode, in the current tenant: the bell and every channel that's on. One that
    can't be sent is logged; the pause stands."""
    from agenttel_server.platform.notifications import notification_service

    at = trip.paused_until.strftime("%H:%M UTC")
    alert = _OnceAlert(
        subject=f"{agent_name} has stopped after {trip.failures} failed cycles",
        body=(
            f"{agent_name}'s last {trip.failures} cycles failed, so it is paused and will try again at {at}, "
            "then less often until a cycle works. Nothing it would decide meanwhile is done. The server log "
            "says why its cycles fail."
        ),
        link=f"/agents/{agent_id}",
    )
    try:
        await notification_service.send_alert(alert, recipient="ops-team", event_type="agent_error", every_channel=True)
    except Exception:
        logger.warning("Couldn't tell anyone that agent %s is paused", agent_id, exc_info=True)


async def tell_recovered(agent_name: str, agent_id: str) -> None:
    """The bell, once a paused agent's cycle works again."""
    from agenttel_server.platform.notifications import notification_service

    try:
        await notification_service.send(
            "in_app", "ops-team", f"{agent_name} is working again",
            f"A cycle of {agent_name} worked, so it runs on its schedule again.",
            event_type="agent_error", severity="info", link=f"/agents/{agent_id}",
        )
    except Exception:
        logger.warning("Couldn't say that agent %s works again", agent_id, exc_info=True)


class _OnceAlert:
    """An alert sent once to everyone, kept in this process (platform/notifications.OwedAlert)."""

    def __init__(self, *, subject: str, body: str, link: str) -> None:
        from agenttel_server.platform.notifications import Alert

        self._alert = Alert(subject=subject, body=body, severity="high", link=link)
        self._taken: set[str] = set()

    def owed(self, to: str):  # noqa: ANN201 -- Alert | None
        return None if to in self._taken else self._alert

    async def still_wanted(self, to: str) -> bool:
        return True

    async def taken(self, to: str) -> bool:
        if to in self._taken:
            return False
        self._taken.add(to)
        return True

    async def not_sent(self, to: str) -> None:
        """Told once: a channel it didn't reach isn't tried again (its record says it wasn't sent)."""
