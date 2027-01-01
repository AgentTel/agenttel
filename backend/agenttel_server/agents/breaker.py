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
that's on, as a high alert is: the notice counts as sent once the bell or a channel has taken it, and
until one has, each pause after sends it again. The agent working again is said on the bell.

What it holds lives in the process that runs cycles: a restart starts it closed. With Redis, that
process also writes each paused tenant's state there (``agenttel:agent-breaker:<agent>:<tenant>``,
expiring after the rest of the pause it's in, two of the agent's cycle intervals and the longest a cycle waits
on an LLM call, with its retries, their waits and a fallback, ``cycle_allowance``: the scheduler runs every agent
and tenant in turn, so a slow tick can come late; a tick that finds it paused writes it again, with the cycle
interval the tenant has then, once it's past half its life or at once when that interval changed; each Redis call gives up after
``REDIS_TIMEOUT_SECONDS``, so a hung Redis doesn't hold the scheduler),
and the API reads it (``refresh_shared``), so the agent page reads error under split roles too, where the API
process runs no agent. A cycle that works clears it, also one an earlier process left: the first in this process
for that tenant deletes it whatever this process saw. Redis failing is warned about once a minute per agent,
always with what failed (its type and message) and with the trace the first time only. A tenant no tick has seen for the
longest wait and a cycle is forgotten.

Per agent, across tenants, Prometheus has the last cycle that worked (0 until one has), the most
failures in a row and how many tenants it's paused for (platform/prometheus.py), refreshed on every
tick. No tenant labels.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from agenttel_server.platform import prometheus

logger = logging.getLogger(__name__)


def _longest_call() -> timedelta:
    """The longest a cycle can wait on one LLM call (platform/llm/resilience.py): every attempt timing out, the
    longest wait between each (its jitter can add half again), then the fallback provider's one call, which has the
    same time limit."""
    from agenttel_server.config import settings

    attempts = max(1, settings.llm_retry_max_attempts)
    return timedelta(seconds=(
        attempts * settings.llm_timeout_seconds
        + (attempts - 1) * 1.5 * settings.llm_retry_max_delay
        + settings.llm_timeout_seconds
    ))

# Agents whose last-success number has been set from a cycle that worked, in this process
_last_success_set: set[str] = set()
# The longest a Redis call may take: one that hangs is a failed one, so the scheduler's tick doesn't wait on it
REDIS_TIMEOUT_SECONDS = 0.5
# How often a Redis that fails is warned about, per agent
REDIS_WARNING_EVERY = timedelta(minutes=1)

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
    notice: PausedNotice | None = None  # this episode's notice to a person, once there is one
    last_seen_at: datetime | None = None  # the last tick for this tenant
    cycle: timedelta = field(default_factory=timedelta)  # the tenant's time between cycles

    @property
    def tripped(self) -> bool:
        """Failed enough in a row to pause: paused, or due its one cycle to try again."""
        return self.pauses > 0

    @property
    def told(self) -> bool:
        """The bell or a channel has taken this episode's notice."""
        return self.notice is not None and self.notice.reached_anyone


@dataclass(frozen=True)
class Trip:
    """A failure that paused the agent for a tenant: until when, after how many failures, whether this is
    the episode's first pause, and whether a person is still to be told (nobody has taken the notice yet)."""

    paused_until: datetime
    failures: int
    first: bool
    tell: bool


class CycleBreaker:
    """The breaker of one agent, for each tenant. ``clock``: the time now, aware (a test passes its own)."""

    def __init__(
        self,
        agent_id: str,
        *,
        threshold: int = 5,
        backoff: Sequence[timedelta] = DEFAULT_BACKOFF,
        clock: Callable[[], datetime] = _utcnow,
        cycle_allowance: timedelta | None = None,
    ) -> None:
        self.agent_id = agent_id
        # The longest one cycle waits on a call (the LLM's time limit; there's no limit on a whole cycle)
        self.cycle_allowance = cycle_allowance if cycle_allowance is not None else _longest_call()
        self.threshold = max(1, threshold)
        self.backoff = tuple(backoff) or DEFAULT_BACKOFF
        self.clock = clock
        self._by_tenant: dict[str, CycleHealth] = {}
        # Tenants another process (the one running cycles) says are tripped (refresh_shared)
        self._shared_tripped: dict[str, bool] = {}
        # Tenants whose shared key this process knows is gone: deleted by it, and not written since
        self._shared_clear: set[str] = set()
        # When this process last wrote each paused tenant's key, and for how long (refresh_paused)
        self._shared_written: dict[str, tuple[datetime, timedelta, timedelta]] = {}
        # When a Redis that failed was last warned about, and whether its trace has been logged once
        self._redis_warned_at: datetime | None = None
        self._redis_traced = False
        self._export()  # each number has a series from the start: 0 until a cycle works or fails

    def health(self, tenant_id: str) -> CycleHealth:
        return self._by_tenant.setdefault(tenant_id, CycleHealth())

    def last_success(self, tenant_id: str) -> datetime | None:
        """When a cycle last worked for this tenant in this process (None: none yet, or the tenant was forgotten)."""
        health = self._by_tenant.get(tenant_id)
        return health.last_success_at if health is not None else None

    @property
    def longest_wait(self) -> timedelta:
        return max(self.backoff)

    def tick(self, tenant_id: str, cycle: timedelta | None = None) -> bool:
        """A tick for this tenant (``cycle``: its time between cycles): it's seen, the tenants no tick has seen
        for the longest wait and a cycle are forgotten, and the numbers are refreshed. True when it's paused."""
        now = self.clock()
        health = self.health(tenant_id)
        health.last_seen_at = now
        if cycle is not None:
            health.cycle = cycle
        for gone in [
            tid for tid, h in self._by_tenant.items()
            if h.last_seen_at is not None and now - h.last_seen_at > self.longest_wait + h.cycle
        ]:
            del self._by_tenant[gone]
        self._export()
        return self.is_paused(tenant_id)

    def is_paused(self, tenant_id: str) -> bool:
        """Whether the agent waits, for this tenant, before trying again."""
        health = self._by_tenant.get(tenant_id)
        return health is not None and health.paused_until is not None and self.clock() < health.paused_until

    def is_tripped(self, tenant_id: str) -> bool:
        """Tripped for this tenant, here or, as last read, in the process that runs its cycles."""
        health = self._by_tenant.get(tenant_id)
        return (health is not None and health.tripped) or self._shared_tripped.get(tenant_id, False)

    def _shared_key(self, tenant_id: str) -> str:
        return f"agenttel:agent-breaker:{self.agent_id}:{tenant_id}"

    async def share(self, tenant_id: str) -> None:
        """Write this tenant's state where the API reads it: tripped, until when, for the rest of the pause it's in,
        two cycle intervals and the cycle allowance; or nothing once closed. Closed, the key is deleted unless this process knows it's
        gone already, so the first cycle that works here clears one an earlier process left."""
        from agenttel_server.platform.redis_client import redis_client

        if not redis_client.configured:
            return
        health = self._by_tenant.get(tenant_id)
        try:
            if health is not None and health.tripped and health.paused_until is not None:
                now = self.clock()
                ttl = max(health.paused_until - now, timedelta()) + 2 * health.cycle + self.cycle_allowance
                self._shared_clear.discard(tenant_id)
                self._shared_written.pop(tenant_id, None)  # until this write is known to have landed
                await asyncio.wait_for(redis_client.set(
                    self._shared_key(tenant_id),
                    json.dumps({"paused_until": health.paused_until.isoformat(), "failures": health.consecutive_failures}),
                    ex=max(1, int(ttl.total_seconds())),
                ), REDIS_TIMEOUT_SECONDS)
                self._shared_written[tenant_id] = (now, ttl, health.cycle)
            elif tenant_id not in self._shared_clear:
                self._shared_written.pop(tenant_id, None)
                await asyncio.wait_for(redis_client.delete(self._shared_key(tenant_id)), REDIS_TIMEOUT_SECONDS)
                self._shared_clear.add(tenant_id)
        except Exception as exc:  # a timeout too: tried again on the next tick
            self._redis_failed("share", tenant_id, exc)

    async def refresh_paused(self, tenant_id: str) -> None:
        """A tick that finds the tenant paused: its key written again (share), with the cycle interval it has now,
        only when this process hasn't written it, the tenant's cycle interval has changed since it did, or it's past
        half its life. Every other paused tick asks nothing of Redis."""
        from agenttel_server.platform.redis_client import redis_client

        if not redis_client.configured:
            return
        written = self._shared_written.get(tenant_id)
        health = self._by_tenant.get(tenant_id)
        if (
            written is None
            or (health is not None and health.cycle != written[2])
            or self.clock() - written[0] >= written[1] / 2
        ):
            await self.share(tenant_id)

    def _redis_failed(self, what: str, tenant_id: str, exc: Exception) -> None:
        """A Redis read or write failed: warned about once a minute for this agent, each time with the error's type
        and message, and with its trace only the first time; the rest at debug."""
        now = self.clock()
        failure = f"{type(exc).__name__}: {exc}"
        if self._redis_warned_at is not None and now - self._redis_warned_at < REDIS_WARNING_EVERY:
            logger.debug("Couldn't %s agent %s's breaker for tenant %s: %s", what, self.agent_id, tenant_id, failure)
            return
        self._redis_warned_at = now
        logger.warning(
            "Couldn't %s agent %s's breaker for tenant %s (Redis): %s; said once a minute",
            what, self.agent_id, tenant_id, failure, exc_info=exc if not self._redis_traced else None,
        )
        self._redis_traced = True

    async def refresh_shared(self, tenant_id: str) -> None:
        """Read what the process running this tenant's cycles wrote (share). A failed read keeps the last one."""
        from agenttel_server.platform.redis_client import redis_client

        if not redis_client.configured:
            return
        try:
            found = await asyncio.wait_for(redis_client.get(self._shared_key(tenant_id)), REDIS_TIMEOUT_SECONDS)
            self._shared_tripped[tenant_id] = found is not None
        except Exception as exc:
            self._redis_failed("read", tenant_id, exc)

    def succeeded(self, tenant_id: str) -> bool:
        """A cycle worked: closed. True when it had tripped, so it has just recovered."""
        health = self.health(tenant_id)
        recovered = health.tripped
        health.consecutive_failures = 0
        health.paused_until = None
        health.pauses = 0
        health.notice = None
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
            trip = Trip(
                paused_until=health.paused_until, failures=health.consecutive_failures,
                first=health.pauses == 1, tell=not health.told,
            )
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
        # Kept once set: a tenant forgotten doesn't take back that a cycle worked
        if successes or self.agent_id not in _last_success_set:
            prometheus.AGENT_LAST_SUCCESS.labels(self.agent_id).set(max(successes).timestamp() if successes else 0)
            if successes:
                _last_success_set.add(self.agent_id)
        prometheus.AGENT_CONSECUTIVE_FAILURES.labels(self.agent_id).set(
            max((h.consecutive_failures for h in healths), default=0),
        )
        prometheus.AGENT_TENANTS_PAUSED.labels(self.agent_id).set(sum(1 for h in healths if h.tripped))


async def tell_paused(agent_name: str, agent_id: str, trip: Trip, health: CycleHealth) -> None:
    """The episode's notice, in the current tenant: the bell and every channel that's on. Sent again on a later
    pause, worded for it, to whoever hasn't taken it, until the bell or a channel has (CycleHealth.told). One that
    can't be sent is logged; the pause stands."""
    from agenttel_server.platform.notifications import notification_service

    at = trip.paused_until.strftime("%H:%M UTC")
    subject = f"{agent_name} has stopped after {trip.failures} failed cycles"
    body = (
        f"{agent_name}'s last {trip.failures} cycles failed, so it is paused and will try again at {at}, "
        "then less often until a cycle works. Nothing it would decide meanwhile is done. The server log "
        "says why its cycles fail."
    )
    if health.notice is None:
        health.notice = PausedNotice(subject=subject, body=body, link=f"/agents/{agent_id}")
    else:
        health.notice.reword(subject=subject, body=body)
    try:
        await notification_service.send_alert(
            health.notice, recipient="ops-team", event_type="agent_error", every_channel=True,
        )
    except Exception:
        logger.warning("Couldn't tell anyone that agent %s is paused", agent_id, exc_info=True)
    if not health.told:
        logger.warning("Nobody has taken the notice that agent %s is paused; the next pause sends it again", agent_id)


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


class PausedNotice:
    """The notice that an agent is paused, owed to the bell and every channel until each has taken it, kept in
    this process (platform/notifications.OwedAlert). One that didn't reach a channel is owed to it again."""

    def __init__(self, *, subject: str, body: str, link: str) -> None:
        self._link = link
        self._taken: set[str] = set()
        self.reword(subject=subject, body=body)

    def reword(self, *, subject: str, body: str) -> None:
        """What's still owed says this: a later pause's wait."""
        from agenttel_server.platform.notifications import Alert

        self._alert = Alert(subject=subject, body=body, severity="high", link=self._link)

    @property
    def reached_anyone(self) -> bool:
        """The bell or a channel has it, or has it on its way."""
        return bool(self._taken)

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
        """It didn't reach ``to``: owed it again, by the next pause's send."""
        self._taken.discard(to)
