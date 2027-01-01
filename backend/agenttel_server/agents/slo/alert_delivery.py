"""Who has a burn alert and who is still owed it, in the SLO agent's memory.

    alert_fired_<slo>_<severity>      when the alert was raised: holds the SLO's alerts back for its window
    alert_handed_<slo>_to_<recipient> the last alert handed to the recipient, by when it was raised, and when
                                      it turned out to have missed them, if it did

    a cycle, the alert firing and held back ──▶ raised again for whoever it missed, or who was never handed it

A recipient is a channel's id, or the bell. For a channel that keeps an alert open it's the account too, on the record:
with another key than the alert was handed to, the channel hasn't had it (``NotificationService.recipient``). The alert's own stamp says nothing about who got it, and a failure
never touches it: raising the alert again for one channel starts no new window for the others, who hear of the
SLO next when they would have. A recipient's record is written whole, so nothing that stops half-way leaves one
saying both. A channel added, or turned back on, while the alert fires was never handed it, so it gets it too.

An alert is about one service and can name several SLOs. Each recipient's message names only those it's owed.

Its resolve message, once its burn stops (``BurnClearDelivery``), is kept the same way:

    resolve_kept_<slo>                 the last clear: when, and the words' entry, for whoever it missed
    resolve_handed_<slo>_to_<recipient> the last resolve handed to the recipient, by when its clear was, and when
                                       it turned out to have missed them, if it did

It goes to whom the alert's rule sends to: the bell, and the channels for a critical or high one. One that missed
it is tried again, on the same spacing, until it has it, an alert it ended fires again, or ``RESOLVE_KEPT_FOR`` has
passed. A page still waiting to go to a channel when its alert clears isn't sent there.

A page and a resolve each go by their own alert, an SLO's at one severity: critical clearing leaves high's page
owed to whoever missed it while high still burns, and a medium alert opening after critical's clear leaves
critical's resolve owed.

A channel that keeps an alert open (``pages``) has one per outage, not one per SLO, so it goes by the outage: it is
owed the resolve of the clear that ends it (``ENDS_OUTAGE`` on the entry, kept with the clear), whatever severity
cleared last, and no longer once any alert on that service has fired since.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from datetime import datetime, timedelta, timezone

from agenttel_server.agents.memory import AgentMemory
from agenttel_server.models.agent import AgentAction
from agenttel_server.platform.notifications import (
    IN_APP,
    Alert,
    channel_and_account,
    due_again,
    goes_to_channels,
    inbox_severity,
)
from agenttel_server.platform.slo.burn_events import (
    RESOLVE_KEPT_FOR,
    RESOLVE_KEPT_PREFIX,
    burn_cleared_stamp,
    open_alerts,
)
from agenttel_server.platform.slo.measure import ALERT_WINDOWS

logger = logging.getLogger(__name__)

# The alert table's severities, most severe first (two rows can share one).
_SEVERITIES = list(dict.fromkeys(row.severity for row in ALERT_WINDOWS))
# A channel that stays down is tried at the next cycle, then less and less often, and at least this often.
_LONGEST_WAIT = timedelta(minutes=2)
# A clear kept whose resolve the bell wasn't handed yet: its first send may still be under way, unless it's this old.
_FIRST_SEND_WAIT = _LONGEST_WAIT

Entry = Mapping[str, object]
# On a clear's entry: whether the clear leaves its service with no burn alert open, as its cleared event's
# ``ends_outage`` says (platform/slo/burn_events.py).
ENDS_OUTAGE = "ends_outage"
# On an alert, and its entry: the minutes until it clears once nothing burns, by its SLO's rows (measure.clears_within).
CLEARS_WITHIN = "clears_within_minutes"


def fired_stamp(slo_id: str, severity: str) -> str:
    return f"alert_fired_{slo_id}_{severity}"


def _handed(slo_id: str, to: str) -> str:
    return f"alert_handed_{slo_id}_to_{channel_and_account(to)[0]}"


def resolve_kept(slo_id: str) -> str:
    return f"{RESOLVE_KEPT_PREFIX}{slo_id}"


def _resolve_handed(slo_id: str, to: str) -> str:
    return f"resolve_handed_{slo_id}_to_{channel_and_account(to)[0]}"


def _handed_record(to: str, raised_at: datetime, missed_at: str | None) -> dict[str, str | None]:
    account = channel_and_account(to)[1]
    return {"raised_at": raised_at.isoformat(), "missed_at": missed_at, **({"account": account} if account else {})}


def _read(memory: AgentMemory, key: str) -> object:
    """``key`` from memory, None when it can't be read: a clear's resolve still goes to the bell."""
    try:
        return memory.get(key)
    except Exception as exc:
        logger.warning("Couldn't read %s from the SLO agent's memory: %s", key, type(exc).__name__)
        return None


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


def _theirs(record: object, to: str) -> object:
    """The record of what was last handed to ``to``'s channel, None when that went to another account than it has now."""
    return record if isinstance(record, dict) and str(record.get("account") or "") == channel_and_account(to)[1] else None


def _is_handed(record: object, raised_at: datetime) -> bool:
    return isinstance(record, dict) and record.get("raised_at") == raised_at.isoformat()


def _owed_now(record: object, raised_at: datetime, now: datetime) -> bool:
    """Whether a recipient with this record is owed the alert raised then, and it's time to try them (``due_again``)."""
    handed = _time(record.get("raised_at")) if isinstance(record, dict) else None
    if handed is None or handed < raised_at:
        return True
    if handed > raised_at:  # it has had a later one since, from another cycle
        return False
    missed_at = _time(record["missed_at"])  # type: ignore[index]
    return missed_at is not None and due_again(raised_at, missed_at, now, _LONGEST_WAIT)


def owed_again(memory: AgentMemory, slo_id: str, raised_at: datetime, recipients: Iterable[str], now: datetime) -> bool:
    """Whether the alert raised then should be raised again for one of these. Not before the bell was handed it,
    the first that is: until then it waits for a person's approval, or was refused."""
    return _is_handed(memory.get(_handed(slo_id, IN_APP)), raised_at) and any(
        _owed_now(_theirs(memory.get(_handed(slo_id, to)), to), raised_at, now) for to in recipients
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
            and _owed_now(_theirs(self._memory.get(_handed(_slo(entry), to)), to), self._raised_at[_slo(entry)], self._now)
        ]

    def owed(self, to: str) -> Alert | None:
        entries = self._owed_entries(to)
        return self._words(entries) if entries else None

    async def taken(self, to: str) -> bool:
        self._taken[to] = self._owed_entries(to)
        await self._write(self._taken[to], to, missed_at=None)
        return True

    async def still_wanted(self, to: str) -> bool:
        """Not once a later alert about the same SLO went to ``to``, or its alert cleared after this was raised."""
        if not self._raised_at:
            return True
        return any(
            self._is_latest(entry, to) and not ended_since(self._memory, entry, self._raised_at[_slo(entry)])
            for entry in self._taken.get(to, [])
        )

    async def not_sent(self, to: str) -> None:
        missed = [entry for entry in self._taken.get(to, []) if self._is_latest(entry, to)]
        await self._write(missed, to, missed_at=datetime.now(timezone.utc).isoformat())

    def _is_latest(self, entry: Entry, to: str) -> bool:
        """Whether ``to`` has been handed no later alert about this SLO: that one's record isn't this one's to change."""
        raised_at = self._raised_at.get(_slo(entry))
        return raised_at is not None and _is_handed(_theirs(self._memory.get(_handed(_slo(entry), to)), to), raised_at)

    async def _write(self, entries: list[Entry], to: str, *, missed_at: str | None) -> None:
        """All in this process first, before anything else can run: another cycle may be asking who is owed what."""
        records = {
            _handed(_slo(entry), to): _handed_record(to, self._raised_at[_slo(entry)], missed_at)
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


def ended_since(memory: AgentMemory, entry: Entry, raised_at: datetime) -> bool:
    """Whether the alert ``entry`` was raised for then has ended: a clear of its own SLO and severity ran after that
    (``burn_cleared_stamp``, once it ran). An SLO has one alert of a severity open at a time, and a clear only ends
    the one open when it runs, so that clear ended this alert, or a later one after this one had ended: either way
    its fired_at is this alert's or later. A clear of the SLO's other severities leaves it burning. One that can't
    be read hasn't ended it: the page still goes."""
    stamp = _read(memory, burn_cleared_stamp(_slo(entry), str(entry.get("severity", ""))))
    cleared_at = _time(stamp.get("at")) if isinstance(stamp, Mapping) and stamp.get("ran") else None
    return cleared_at is not None and cleared_at >= raised_at


def _worst_cleared(entry: Entry) -> str:
    """The most severe severity a clear's entry ends."""
    cleared = [str(one.get("severity", "")) for one in entry.get("severities") or [] if isinstance(one, Mapping)]  # type: ignore[union-attr]
    ranked = [severity for severity in _SEVERITIES if severity in cleared]
    return ranked[0] if ranked else (cleared[0] if cleared else "medium")


def resolve_goes_to(entry: Entry, to: str, pages: Collection[str] = ()) -> bool:
    """Whether a clear's resolve goes to ``to`` by the alert's rule: the bell always, a channel for a critical or high
    one. A channel that keeps an alert open (in ``pages``) gets the one that ends the outage, and only that one: a
    medium alert can be the last to clear on a service whose critical one opened the alert there. An outage that only
    ever had medium alerts opened nothing there, and closing what isn't open does nothing."""
    if to == IN_APP:
        return True
    if to in pages:
        return entry.get(ENDS_OUTAGE) is True
    return goes_to_channels(inbox_severity(_worst_cleared(entry)))


def _fired_again_since(memory: AgentMemory, open_key: str, entry: Entry, cleared_at: datetime) -> bool:
    """Whether an alert the clear's entry ended, its SLO at one of the severities it lists, opened again after it
    (``OPEN_BURN_ALERTS``, ``open_key``): that alert's own page says it burns again. Another severity opening
    leaves the resolve owed, as the alert it ended did stop. An entry that lists none goes by any severity."""
    opened = _read(memory, open_key)
    severities = opened.get(_slo(entry)) if isinstance(opened, dict) else None
    ended = {str(one.get("severity", "")) for one in entry.get("severities") or [] if isinstance(one, Mapping)}  # type: ignore[union-attr]
    return isinstance(severities, dict) and any(
        (at := _time(alert.get("fired_at") if isinstance(alert, dict) else None)) is not None and at > cleared_at
        for severity, alert in severities.items() if not ended or severity in ended
    )


def _outage_since(memory: AgentMemory, open_key: str, entry: Entry, cleared_at: datetime) -> bool:
    """Whether any alert on the entry's service, of any SLO and severity, fired after the clear: that is a new outage
    under the same key, and a late resolve would close its alert."""
    return any(
        str(alert.get("service") or "") == str(entry.get("service") or "")
        and (at := _time(alert.get("fired_at"))) is not None and at > cleared_at
        for severities in open_alerts(_read(memory, open_key)).values() for alert in severities.values()
    )


def _resolve_wanted(
    memory: AgentMemory, open_key: str, entry: Entry, to: str, cleared_at: datetime, pages: Collection[str] | None,
) -> bool:
    """Whether ``to`` should still hear that the entry's burn stopped: it is one the resolve goes to, and what the
    clear ended hasn't come back, its alerts for a message, its outage for a channel that keeps an alert open.
    ``pages`` None: which channels keep an alert open couldn't be read, so no channel can be told apart from one
    that does. The bell alone, then; the channels are owed it still, at a later cycle."""
    if pages is None:
        return to == IN_APP
    came_back = _outage_since if to in pages else _fired_again_since
    return resolve_goes_to(entry, to, pages) and not came_back(memory, open_key, entry, cleared_at)


class BurnClearDelivery:
    """A clear's resolve message on its way out (``platform.notifications.OwedAlert``), kept by SLO and recipient.

    A new one goes to whoever the alert's rule names (``resolve_goes_to``). One sent again (``action.finishes``:
    when each SLO's clear was) goes to whoever that missed. Not once an alert it ended has fired again.
    """

    def __init__(
        self, memory: AgentMemory, action: AgentAction, entries: Sequence[Entry], words: Callable[[list[Entry]], Alert],
        *, open_key: str, pages: Collection[str] | None = (),
    ) -> None:
        self._memory = memory
        self._now = datetime.now(timezone.utc)
        self._open_key = open_key
        self._pages = pages
        self._words = words
        self._cleared_at: dict[str, datetime] = (
            dict(action.finishes) or dict.fromkeys((_slo(entry) for entry in entries), action.executed_at or self._now)
        )
        self.entries = [entry for entry in entries if _slo(entry) in self._cleared_at]
        self._taken: dict[str, list[Entry]] = {}

    async def keep(self) -> None:
        """The clear, kept before anything is sent: whoever it misses, the server stopping too, can be sent it again."""
        for entry in self.entries:
            await self._save(resolve_kept(_slo(entry)), {
                "cleared_at": self._cleared_at[_slo(entry)].isoformat(), "entry": dict(entry),
            })

    def _owed_entries(self, to: str) -> list[Entry]:
        return [
            entry for entry in self.entries
            if _resolve_wanted(self._memory, self._open_key, entry, to, self._cleared_at[_slo(entry)], self._pages)
            and _owed_now(_theirs(_read(self._memory, _resolve_handed(_slo(entry), to)), to), self._cleared_at[_slo(entry)], self._now)
        ]

    def owed(self, to: str) -> Alert | None:
        entries = self._owed_entries(to)
        return self._words(entries) if entries else None

    async def taken(self, to: str) -> bool:
        self._taken[to] = self._owed_entries(to)
        await self._write(self._taken[to], to, missed_at=None)
        return True

    async def still_wanted(self, to: str) -> bool:
        return any(
            self._is_latest(entry, to)
            and _resolve_wanted(self._memory, self._open_key, entry, to, self._cleared_at[_slo(entry)], self._pages)
            for entry in self._taken.get(to, [])
        )

    async def not_sent(self, to: str) -> None:
        missed = [entry for entry in self._taken.get(to, []) if self._is_latest(entry, to)]
        await self._write(missed, to, missed_at=datetime.now(timezone.utc).isoformat())

    def _is_latest(self, entry: Entry, to: str) -> bool:
        return _is_handed(_theirs(_read(self._memory, _resolve_handed(_slo(entry), to)), to), self._cleared_at[_slo(entry)])

    async def _write(self, entries: list[Entry], to: str, *, missed_at: str | None) -> None:
        records = {
            _resolve_handed(_slo(entry), to): _handed_record(to, self._cleared_at[_slo(entry)], missed_at)
            for entry in entries
        }
        try:
            for key, record in records.items():
                self._memory.set_sync(key, record)
        except Exception as exc:
            logger.warning("Couldn't keep who has a burn alert's resolve: %s", type(exc).__name__)
            return
        for key, record in records.items():
            await self._save(key, record)

    async def _save(self, key: str, value: object) -> None:
        try:
            await self._memory.set(key, value)
        except Exception as exc:
            logger.warning("Couldn't save a burn alert's clear or who has its resolve: %s", type(exc).__name__)


def recent_clears(memory: AgentMemory, kept_keys: Iterable[str], now: datetime) -> list[str]:
    """The ``resolve_kept`` keys of clears within ``RESOLVE_KEPT_FOR``: the only ones a resolve can still be owed for."""
    recent: list[str] = []
    for key in kept_keys:
        kept = _read(memory, key)
        cleared_at = _time(kept.get("cleared_at")) if isinstance(kept, dict) else None
        if cleared_at is not None and now - cleared_at < RESOLVE_KEPT_FOR:
            recent.append(key)
    return recent


def resolves_owed(
    memory: AgentMemory, kept_keys: Iterable[str], recipients: Sequence[str], now: datetime, *, open_key: str,
    pages: Collection[str] | None = (),
) -> list[tuple[datetime, Entry]]:
    """The clears (``resolve_kept`` keys) whose resolve somebody of ``recipients`` missed and is due again: each
    one's time and entry. Not past ``RESOLVE_KEPT_FOR``, nor once an alert it ended has fired again, nor while its first send
    may still be under way (the bell not handed it yet, for ``_FIRST_SEND_WAIT``)."""
    owed: list[tuple[datetime, Entry]] = []
    for key in kept_keys:
        kept = _read(memory, key)
        if not isinstance(kept, dict) or not isinstance(kept.get("entry"), dict):
            continue
        cleared_at, entry = _time(kept.get("cleared_at")), kept["entry"]
        slo_id = _slo(entry)
        if cleared_at is None or not slo_id or now - cleared_at >= RESOLVE_KEPT_FOR:
            continue
        if not _is_handed(_read(memory, _resolve_handed(slo_id, IN_APP)), cleared_at) and now - cleared_at < _FIRST_SEND_WAIT:
            continue
        if any(
            _resolve_wanted(memory, open_key, entry, to, cleared_at, pages)
            and _owed_now(_theirs(_read(memory, _resolve_handed(slo_id, to)), to), cleared_at, now)
            for to in recipients
        ):
            owed.append((cleared_at, entry))
    return owed


def _window_hours(entry: Entry) -> float:
    window = entry.get("alert_window")
    return float(window.get("long_window_hours") or 0) if isinstance(window, Mapping) else 0.0


def _slo(entry: Entry) -> str:
    return str(entry.get("slo_id", ""))
