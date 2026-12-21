"""Who has a burn alert and who is still owed it, in the SLO agent's memory.

    alert_fired_<slo>_<severity>      when the alert was raised: holds the SLO's alerts back for its window
    alert_handed_<slo>_to_<recipient> the last alert handed to the recipient, by when it was raised, and when
                                      it turned out to have missed them, if it did

    a cycle, the alert firing and held back ──▶ raised again for whoever it missed, or who was never handed it

A recipient is a channel's id, or the bell. The alert's own stamp says nothing about who got it, and a failure
never touches it: raising the alert again for one channel starts no new window for the others, who hear of the
SLO next when they would have. A recipient's record is written whole, so nothing that stops half-way leaves one
saying both. A channel added, or turned back on, while the alert fires was never handed it, so it gets it too.

An alert is about one service and can name several SLOs. Each recipient's message names only those it's owed.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime, timedelta, timezone

from agenttel_server.agents.memory import AgentMemory
from agenttel_server.models.agent import AgentAction
from agenttel_server.platform.notifications import IN_APP, Alert
from agenttel_server.platform.slo.measure import ALERT_WINDOWS

logger = logging.getLogger(__name__)

# The alert table's severities, most severe first (two rows can share one).
_SEVERITIES = list(dict.fromkeys(row.severity for row in ALERT_WINDOWS))
# A channel that stays down is tried at the next cycle, then less and less often, and at least this often.
_LONGEST_WAIT = timedelta(minutes=2)

Entry = Mapping[str, object]


def fired_stamp(slo_id: str, severity: str) -> str:
    return f"alert_fired_{slo_id}_{severity}"


def _handed(slo_id: str, to: str) -> str:
    return f"alert_handed_{slo_id}_to_{to}"


def _time(value: object) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None


def raised_within(stamp: Callable[[str], object], severity: str, hours: float, now: datetime) -> datetime | None:
    """When an alert this bad or worse was last stamped, if that's in the last ``hours``. ``stamp``: a severity's."""
    at_or_above = _SEVERITIES[: _SEVERITIES.index(severity) + 1] if severity in _SEVERITIES else [severity]
    times = [at for fired in at_or_above if (at := _time(stamp(fired))) is not None]
    return max((at for at in times if now - at < timedelta(hours=hours)), default=None)


def _is_handed(record: object, raised_at: datetime) -> bool:
    return isinstance(record, dict) and record.get("raised_at") == raised_at.isoformat()


def _owed_now(record: object, raised_at: datetime, now: datetime) -> bool:
    """Whether a recipient with this record is owed the alert raised then, and it's time to try them.

    The wait is half the time the alert had been out when it last missed them: none to speak of for a blip."""
    handed = _time(record.get("raised_at")) if isinstance(record, dict) else None
    if handed is None or handed < raised_at:
        return True
    if handed > raised_at:  # it has had a later one since, from another cycle
        return False
    missed_at = _time(record["missed_at"])  # type: ignore[index]
    return missed_at is not None and now - missed_at >= min((missed_at - raised_at) / 2, _LONGEST_WAIT)


def owed_again(memory: AgentMemory, slo_id: str, raised_at: datetime, recipients: Iterable[str], now: datetime) -> bool:
    """Whether the alert raised then should be raised again for one of these. Not before the bell was handed it,
    the first that is: until then it waits for a person's approval, or was refused."""
    return _is_handed(memory.get(_handed(slo_id, IN_APP)), raised_at) and any(
        _owed_now(memory.get(_handed(slo_id, to)), raised_at, now) for to in recipients
    )


class BurnAlertDelivery:
    """One burn alert on its way out (``platform.notifications.OwedAlert``).

    A new one (``action.due_stamps``) goes to everyone. One raised again (``action.finishes``: when each SLO's
    alert was raised) goes to whoever that missed. One with neither was approved by a person: it goes to
    everyone, once, and a failure isn't tried again, as nothing decides it again.
    """

    def __init__(
        self, memory: AgentMemory, action: AgentAction, entries: Sequence[Entry], words: Callable[[list[Entry]], Alert],
    ) -> None:
        self._memory = memory
        self._action = action
        self._now = datetime.now(timezone.utc)
        self.entries = self._still_due(list(entries))
        self._words = words
        self._raised_at: dict[str, datetime] = dict(action.finishes) or dict.fromkeys(action.due_stamps, self._now)
        self._taken: dict[str, list[Entry]] = {}

    def _still_due(self, entries: list[Entry]) -> list[Entry]:
        """The entries whose alert is raised here, stamped in this process before anything else can run. One that
        another cycle raised since this was decided is that cycle's to send; with no other, this does nothing."""
        due = dict(self._action.due_stamps)
        if not due:
            return entries
        self._action.due_stamps.clear()  # an SLO removed since has no entry, and is due none
        still: list[Entry] = []
        for entry in entries:
            at = raised_within(self._fired(_slo(entry)), str(entry.get("severity", "")), _window_hours(entry), self._now)
            if at is None:
                self._action.due_stamps[_slo(entry)] = due[_slo(entry)]
                self._memory.set_sync(due[_slo(entry)], self._now.isoformat())
                still.append(entry)
            elif not still:
                self._action.finishes[_slo(entry)] = at
        if still:
            self._action.finishes.clear()
        return still

    def _fired(self, slo_id: str) -> Callable[[str], object]:
        return lambda severity: self._memory.get(fired_stamp(slo_id, severity))

    async def save_stamps(self) -> None:
        for key in self._action.due_stamps.values():
            self._action.stamps.append(key)
            await self._save(key, self._now.isoformat())

    def _owed_entries(self, to: str) -> list[Entry]:
        """By the records for a new alert too: another cycle can have raised it again for ``to`` meanwhile."""
        if not self._raised_at:
            return [] if to in self._taken else self.entries
        return [
            entry for entry in self.entries if _slo(entry) in self._raised_at
            and _owed_now(self._memory.get(_handed(_slo(entry), to)), self._raised_at[_slo(entry)], self._now)
        ]

    def owed(self, to: str) -> Alert | None:
        entries = self._owed_entries(to)
        return self._words(entries) if entries else None

    async def taken(self, to: str) -> None:
        self._taken[to] = self._owed_entries(to)
        await self._write(self._taken[to], to, missed_at=None)

    def still_wanted(self, to: str) -> bool:
        return not self._raised_at or any(self._is_latest(entry, to) for entry in self._taken.get(to, []))

    async def not_sent(self, to: str) -> None:
        missed = [entry for entry in self._taken.get(to, []) if self._is_latest(entry, to)]
        await self._write(missed, to, missed_at=datetime.now(timezone.utc).isoformat())

    def _is_latest(self, entry: Entry, to: str) -> bool:
        """Whether ``to`` has been handed no later alert about this SLO: that one's record isn't this one's to change."""
        raised_at = self._raised_at.get(_slo(entry))
        return raised_at is not None and _is_handed(self._memory.get(_handed(_slo(entry), to)), raised_at)

    async def _write(self, entries: list[Entry], to: str, *, missed_at: str | None) -> None:
        """All in this process first, before anything else can run: another cycle may be asking who is owed what."""
        records = {
            _handed(_slo(entry), to): {"raised_at": self._raised_at[_slo(entry)].isoformat(), "missed_at": missed_at}
            for entry in entries if _slo(entry) in self._raised_at
        }
        for key, record in records.items():
            self._memory.set_sync(key, record)
        for key, record in records.items():
            await self._save(key, record)

    async def _save(self, key: str, value: object) -> None:
        """What can't be saved still counts in this process, and the alert still goes."""
        try:
            await self._memory.set(key, value)
        except Exception as exc:
            logger.warning("Couldn't save when a burn alert was raised or who has it: %s", type(exc).__name__)

    async def give_up_unless_handed_over(self) -> None:
        """For one that breaks off. An SLO whose alert nobody was handed was never raised: its stamp would hold
        back its alerts, rows below it too, for its whole window. Of the others, whoever is left is owed it."""
        for slo_id, key in self._action.due_stamps.items():
            if not _is_handed(self._memory.get(_handed(slo_id, IN_APP)), self._now):
                await self._save(key, None)


def _window_hours(entry: Entry) -> float:
    window = entry.get("alert_window")
    return float(window.get("long_window_hours") or 0) if isinstance(window, Mapping) else 0.0


def _slo(entry: Entry) -> str:
    return str(entry.get("slo_id", ""))
