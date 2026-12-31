"""Who has a budget warning that needs action, and who is still owed it, in the Error Budget agent's memory.

    warning_kept_<service>              the service's last high or critical warning: when it was raised, the zone the
                                        service was in, whether it was frozen, whether it's about a deploy, its words
    warning_handed_<service>_to_<recipient>  the last one handed to the recipient, by when it was raised, and when it
                                        turned out to have missed them, if it did

    a cycle, the service still in that zone ──▶ sent again to whoever it missed, or who was never handed it
      (or a worse one, about a deploy)

A recipient is a channel's id, or the bell. Both outlive a restart, so one sends nobody a second copy and still
serves a channel that was down. A service has one warning kept: a later high or critical one takes its place, and
what's still waiting to go of the earlier one isn't sent. A medium one ends it too, unless it's about a deploy, which
the medium one doesn't mention. It's kept until it's over (``over_in``, ``over_once_frozen_is``) or ``KEPT_FOR`` has
passed.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from agenttel_server.agents.memory import AgentMemory
from agenttel_server.platform.notifications import Alert, due_again

logger = logging.getLogger(__name__)

_KEPT = "warning_kept_"
# What of a warning's Alert is kept.
_ALERT_PARTS = ("subject", "body", "severity", "link")
# How long a warning that missed someone is tried again for them.
KEPT_FOR = timedelta(hours=24)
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

    def over_in(self, zone: str) -> bool:
        """Whether a service now in ``zone`` has left what this warned about: its budget recovered, or reached red,
        where what to do is no longer what this says. A deploy to roll back is one while the budget falls further."""
        if zone == self.zone or {zone, self.zone} <= _LOW_ZONES:
            return False
        return not (self.about_deploy and self._worse(zone))

    def over_once_frozen_is(self, frozen: bool) -> bool:
        """Whether the service being frozen or not by now ended this: it says what to do about deploys, and that has
        changed. A deploy to roll back is still one once the service is frozen."""
        return frozen != self.frozen and not (self.about_deploy and frozen)

    def goes_again_in(self, zone: str) -> bool:
        """Whether whoever missed it is sent it with the service now in ``zone``: the zone it was raised in, or for
        one about a deploy a worse one too."""
        return zone == self.zone or (self.about_deploy and self._worse(zone))

    def _worse(self, zone: str) -> bool:
        return zone in _ZONES and self.zone in _ZONES and _ZONES.index(zone) > _ZONES.index(self.zone)


def _handed(service: str, to: str) -> str:
    return f"warning_handed_{service}_to_{to}"


def _time(value: object) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None


def kept_warning(memory: AgentMemory, service: str) -> KeptWarning | None:
    """The service's last warning that went to the channels, None once it's over, and for a record this can't read:
    one bad record mustn't stop the cycle."""
    kept = memory.get(f"{_KEPT}{service}")
    if not isinstance(kept, dict):
        return None
    raised_at = _time(kept.get("raised_at"))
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


class WarningDelivery:
    """One budget warning on its way out (``platform.notifications.OwedAlert``)."""

    def __init__(self, memory: AgentMemory, warning: KeptWarning) -> None:
        self._memory = memory
        self._warning = warning

    async def keep(self) -> None:
        """Kept before it's sent, in the place of the service's last one: whoever it misses, the server stopping
        too, can be sent it again."""
        warning = self._warning
        await _save(self._memory, f"{_KEPT}{warning.service}", {
            "raised_at": warning.raised_at.isoformat(), "zone": warning.zone, "about_deploy": warning.about_deploy,
            "frozen": warning.frozen, **{part: getattr(warning.alert, part) for part in _ALERT_PARTS},
        })

    def owed(self, to: str) -> Alert | None:
        handed = self._memory.get(_handed(self._warning.service, to))
        if isinstance(handed, dict) and handed.get("raised_at") == self._warning.raised_at.isoformat():
            missed_at = _time(handed.get("missed_at"))
            if missed_at is None or not due_again(
                self._warning.raised_at, missed_at, datetime.now(timezone.utc), _LONGEST_WAIT,
            ):
                return None
        return self._warning.alert

    async def still_wanted(self, to: str) -> bool:
        kept = kept_warning(self._memory, self._warning.service)
        return kept is not None and kept.raised_at == self._warning.raised_at

    async def taken(self, to: str) -> bool:
        if self.owed(to) is None or not await self.still_wanted(to):  # another cycle is sending it, or a later one is
            return False
        await self._write(to, missed_at=None)
        return True

    async def not_sent(self, to: str) -> None:
        if await self.still_wanted(to):  # a later one's record isn't this one's to change
            await self._write(to, missed_at=datetime.now(timezone.utc).isoformat())

    async def _write(self, to: str, *, missed_at: str | None) -> None:
        await _save(self._memory, _handed(self._warning.service, to), {
            "raised_at": self._warning.raised_at.isoformat(), "missed_at": missed_at,
        })


def kept_services(memory: AgentMemory) -> list[str]:
    """The services with a warning kept."""
    return [key.removeprefix(_KEPT) for key in memory.keys_with_prefix(_KEPT) if memory.get(key) is not None]


async def warnings_owed(
    memory: AgentMemory, zones: Mapping[str, str], recipients: Iterable[str], now: datetime,
) -> list[KeptWarning]:
    """The kept warnings somebody of ``recipients`` missed and is due again, that still go in their service's zone
    (``goes_again_in``). ``zones``: each service's zone now; one with none, its budget unread, is left as it is. One
    that's over, unreadable or older than ``KEPT_FOR`` is forgotten."""
    to = list(recipients)
    owed: list[KeptWarning] = []
    for service in kept_services(memory):
        warning = kept_warning(memory, service)
        zone = zones.get(service)
        if warning is None or now - warning.raised_at >= KEPT_FOR or (zone is not None and warning.over_in(zone)):
            await forget_warning(memory, service)
        elif zone is not None and warning.goes_again_in(zone) and any(WarningDelivery(memory, warning).owed(one) for one in to):
            owed.append(warning)
    return owed
