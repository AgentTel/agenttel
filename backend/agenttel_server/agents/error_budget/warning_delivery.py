"""Who has a budget warning that needs action, and who is still owed it, in the Error Budget agent's memory.

    warning_kept_<service>              the service's last high or critical warning: when it was raised, the zone the
                                        service was in, whether it was frozen, whether it's about a deploy, its words
    warning_handed_<service>_to_<recipient>  the last one handed to the recipient, by when it was raised, its zone, and
                                        when it turned out to have missed them, if it did; and the one before it that
                                        they have

    a cycle, the service still in that zone ──▶ sent again to whoever it missed, or who was never handed it
      (or a worse one, about a deploy)

A recipient is a channel's id, or the bell. Both outlive a restart, so one sends nobody a second copy and still
serves a channel that was down. A service has one warning kept: a later high or critical one takes its place, and
what's still waiting to go of the earlier one isn't sent. A medium one ends it too, unless it's about a deploy, which
the medium one doesn't mention. It's kept until it's over (``over_in``, ``over_once_frozen_is``) or ``KEPT_FOR`` has
passed.

A budget at a zone's edge crosses it again and again. A channel that has a service's warning isn't sent another for
``QUIET_FOR``, unless the zone is worse: it stays in the bell, which gets every one.

    orange ──▶ sent    green, orange again ──▶ the bell only    red ──▶ sent    orange a day after red ──▶ sent

A channel added after a warning was raised never gets that one: it was news before the channel was there.

A deploy to roll back is news of its own: its warning always goes, and counts for no zone.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from agenttel_server.agents.memory import AgentMemory
from agenttel_server.models.notification import NotificationChannel
from agenttel_server.platform.notifications import (
    IN_APP,
    Alert,
    due_again,
    notification_service,
)
from agenttel_server.platform.telemetry_store.series import to_utc

logger = logging.getLogger(__name__)

_KEPT = "warning_kept_"
# What of a warning's Alert is kept.
_ALERT_PARTS = ("subject", "body", "severity", "link")
# How long a warning that missed someone is tried again for them.
KEPT_FOR = timedelta(hours=24)
# How long a channel that has a service's warning gets no other one, unless its zone is worse: from when that one was
# decided, however late it reached the channel.
QUIET_FOR = timedelta(hours=24)
# A channel that stays down is tried at the next cycle, then less and less often, and at least this often.
_LONGEST_WAIT = timedelta(minutes=15)
# The zones a service's own warnings are about: moving between them is one low budget, not a recovery.
_LOW_ZONES = frozenset({"yellow", "orange"})
# From the most budget left to the least.
_ZONES = ("green", "yellow", "orange", "red")


@dataclass(frozen=True)
class KeptWarning:
    service: str
    zone: str
    raised_at: datetime
    alert: Alert
    about_deploy: bool = False
    frozen: bool = False
    # When the agent decided it, a moment before it was raised; None counts as then.
    decided_at: datetime | None = None

    def over_in(self, zone: str) -> bool:
        """Whether a service now in ``zone`` has left what this warned about: its budget recovered, or reached red,
        where what to do is no longer what this says. A deploy to roll back is one while the budget falls further."""
        if zone == self.zone or {zone, self.zone} <= _LOW_ZONES:
            return False
        return not (self.about_deploy and _worse(zone, than=self.zone))

    def over_once_frozen_is(self, frozen: bool) -> bool:
        """Whether the service being frozen or not by now ended this: it says what to do about deploys, and that has
        changed. A deploy to roll back is still one once the service is frozen."""
        return frozen != self.frozen and not (self.about_deploy and frozen)

    def goes_again_in(self, zone: str) -> bool:
        """Whether whoever missed it is sent it with the service now in ``zone``: the zone it was raised in, or for
        one about a deploy a worse one too."""
        return zone == self.zone or (self.about_deploy and _worse(zone, than=self.zone))


def _worse(zone: str, *, than: str) -> bool:
    return zone in _ZONES and than in _ZONES and _ZONES.index(zone) > _ZONES.index(than)


def _handed(service: str, to: str) -> str:
    return f"warning_handed_{service}_to_{to}"


def _time(value: object) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None


def _had(handed: object) -> dict[str, object] | None:
    """The last warning about a zone that a recipient has, by its zone and when it was decided and raised: the one
    handed to them last, or the one before when that missed them or was about a deploy."""
    if not isinstance(handed, dict):
        return None
    if handed.get("zone") and handed.get("missed_at") is None:
        return {part: handed.get(part) for part in ("zone", "raised_at", "decided_at")}
    before = handed.get("before")
    return before if isinstance(before, dict) else None


def kept_warning(memory: AgentMemory, service: str) -> KeptWarning | None:
    """The service's last warning that went to the channels, None once it's over, and for a record this can't read:
    one bad record mustn't stop the cycle."""
    kept = memory.get(f"{_KEPT}{service}")
    if not isinstance(kept, dict):
        return None
    raised_at, decided_at = _time(kept.get("raised_at")), _time(kept.get("decided_at"))
    try:
        alert = Alert(**{part: kept[part] for part in _ALERT_PARTS})
        zone = str(kept["zone"])
    except KeyError:
        return None
    if raised_at is None or raised_at.tzinfo is None:
        return None
    return KeptWarning(
        service=service, zone=zone, raised_at=raised_at, alert=alert,
        about_deploy=kept.get("about_deploy") is True, frozen=kept.get("frozen") is True,
        decided_at=decided_at if decided_at is not None and decided_at.tzinfo is not None else None,
    )


async def _save(memory: AgentMemory, key: str, value: object) -> None:
    """In this process first, before anything else can run. What can't be saved still counts here, and the
    warning still goes."""
    memory.set_sync(key, value)
    try:
        await memory.set(key, value)
    except Exception as exc:
        logger.warning("Couldn't save a budget warning or who has it: %s", type(exc).__name__)


async def forget_warning(memory: AgentMemory, service: str) -> None:
    """The service's last warning is over: nobody is owed it any more."""
    if memory.get(f"{_KEPT}{service}") is not None:
        await _save(memory, f"{_KEPT}{service}", None)


async def replaced_in_the_bell(memory: AgentMemory, service: str) -> None:
    """A medium or low warning on the service went to the bell: it says how its budget stands now, so what's kept is
    over, unless that's about a deploy."""
    kept = kept_warning(memory, service)
    if kept is None or not kept.about_deploy:
        await forget_warning(memory, service)


def _there_at(raised_at: datetime, channel: NotificationChannel) -> bool:
    """Whether the channel had been added by then. An edit doesn't change when it was; one whose time can't be read
    counts as there, rather than never getting a warning."""
    added_at = _time(channel.created_at)
    return added_at is None or to_utc(added_at) <= raised_at


async def channels_now() -> list[NotificationChannel]:
    """The tenant's channels that are on, or an empty list when they can't be read: the bell still gets the warning,
    and they get it at a later cycle."""
    try:
        # One that keeps an alert open gets burn alerts alone, so it's never handed a warning, nor owed one.
        return [channel for channel in await notification_service.channels_on() if not notification_service.takes_events(channel)]
    except Exception as exc:
        logger.warning("Couldn't read the channels a budget warning goes to: %s", type(exc).__name__)
        return []


class WarningDelivery:
    """One budget warning on its way out (``platform.notifications.OwedAlert``), to the bell and those of ``channels``,
    the tenant's now, that were there when it was raised. One this doesn't know, as it was added since, is owed nothing."""

    def __init__(self, memory: AgentMemory, warning: KeptWarning, channels: Collection[NotificationChannel]) -> None:
        self._memory = memory
        self._warning = warning
        self._to = {IN_APP, *(channel.id for channel in channels if _there_at(warning.raised_at, channel))}

    async def keep(self) -> None:
        """Kept before it's sent, in the place of the service's last one: whoever it misses, the server stopping
        too, can be sent it again."""
        warning = self._warning
        await _save(self._memory, f"{_KEPT}{warning.service}", {
            "raised_at": warning.raised_at.isoformat(), "zone": warning.zone, "about_deploy": warning.about_deploy,
            "frozen": warning.frozen, "decided_at": warning.decided_at.isoformat() if warning.decided_at else None,
            **{part: getattr(warning.alert, part) for part in _ALERT_PARTS},
        })

    def owed(self, to: str) -> Alert | None:
        if to not in self._to:
            return None
        handed = self._memory.get(_handed(self._warning.service, to))
        if isinstance(handed, dict) and handed.get("raised_at") == self._raised_at:
            missed_at = _time(handed.get("missed_at"))
            if missed_at is None or not due_again(
                self._warning.raised_at, missed_at, datetime.now(timezone.utc), _LONGEST_WAIT,
            ):
                return None
        if to != IN_APP and self._stays_in_the_bell(_had(handed)):
            return None
        return self._warning.alert

    async def still_wanted(self, to: str) -> bool:
        kept = kept_warning(self._memory, self._warning.service)
        if kept is not None and kept.raised_at == self._warning.raised_at:
            return True
        await self.not_sent(to)  # over while it waited to go, so it doesn't: ``to`` never had it
        return False

    async def taken(self, to: str) -> bool:
        if self.owed(to) is None or not await self.still_wanted(to):  # another cycle is sending it, or a later one is
            return False
        handed = self._memory.get(_handed(self._warning.service, to))
        again = isinstance(handed, dict) and handed.get("raised_at") == self._raised_at
        await _save(self._memory, _handed(self._warning.service, to), {
            "raised_at": self._raised_at, "missed_at": None, "zone": None if self._warning.about_deploy else self._warning.zone,
            "decided_at": self._decided_at.isoformat(), "before": handed.get("before") if again else _had(handed),
        })
        return True

    async def not_sent(self, to: str) -> None:
        """Also once a later warning took this one's place: ``to`` hasn't had this, so it keeps no later one from them.
        A later one handed to them since has a record of its own, of which only the one before can be this."""
        key = _handed(self._warning.service, to)
        handed = self._memory.get(key)
        if not isinstance(handed, dict):
            return
        before = handed.get("before")
        if handed.get("raised_at") == self._raised_at:
            await _save(self._memory, key, {**handed, "missed_at": datetime.now(timezone.utc).isoformat()})
        elif isinstance(before, dict) and before.get("raised_at") == self._raised_at:
            await _save(self._memory, key, {**handed, "before": None})

    @property
    def _raised_at(self) -> str:
        return self._warning.raised_at.isoformat()

    @property
    def _decided_at(self) -> datetime:
        return self._warning.decided_at or self._warning.raised_at

    def _stays_in_the_bell(self, had: Mapping[str, object] | None) -> bool:
        """Whether a channel that has ``had`` isn't sent this one: decided within ``QUIET_FOR`` of it, in no worse zone.
        Not by now: one that stayed in the bell isn't sent when the day is over. Nor by when they were raised: the agent
        warns again a day after it decided the last one, and that one can have taken longer to be raised."""
        had_at = _time(had.get("decided_at")) if had else None
        if had is None or had_at is None or had_at.tzinfo is None or self._warning.about_deploy:
            return False
        zone = str(had.get("zone"))
        same_or_better = self._warning.zone == zone or _worse(zone, than=self._warning.zone)
        return same_or_better and self._decided_at - had_at < QUIET_FOR


def kept_services(memory: AgentMemory) -> list[str]:
    """The services with a warning kept."""
    return [key.removeprefix(_KEPT) for key in memory.keys_with_prefix(_KEPT) if memory.get(key) is not None]


async def warnings_owed(
    memory: AgentMemory, zones: Mapping[str, str], channels: Collection[NotificationChannel], now: datetime,
) -> list[KeptWarning]:
    """The kept warnings the bell or one of ``channels`` missed and is due again, that still go in their service's zone
    (``goes_again_in``). ``zones``: each service's zone now; one with none, its budget unread, is left as it is. One
    that's over, unreadable or older than ``KEPT_FOR`` is forgotten."""
    to = [IN_APP, *(channel.id for channel in channels)]
    owed: list[KeptWarning] = []
    for service in kept_services(memory):
        warning = kept_warning(memory, service)
        zone = zones.get(service)
        if warning is None or now - warning.raised_at >= KEPT_FOR or (zone is not None and warning.over_in(zone)):
            await forget_warning(memory, service)
        elif zone is not None and warning.goes_again_in(zone):
            delivery = WarningDelivery(memory, warning, channels)
            if any(delivery.owed(one) for one in to):
                owed.append(warning)
    return owed
