"""When an agent may try an action again that the policy's rate limits refused, or that failed.

    gate_action returns the action
      ├─ refused by a rate limit ──▶ after_refusal ──▶ a record: again once the cap's window has passed
      ├─ refused for good ─────────▶ after_refusal ──▶ None: never again (policy.refused_for_good)
      ├─ failed ───────────────────▶ after_failure ──▶ a record: again after 1, 2, 4… cycles, at most 30 minutes
      └─ ran, asked, or only recorded ──▶ clear, as when the action is no longer wanted

    a later cycle ──▶ load ──▶ due? ──▶ the agent decides the action again, through the gate as before
    refused for 24 hours ──▶ tell_if_refused_too_long: a person hears of it once, in the app, and the tries go on

For any agent's ``act()``, after ``gate_action`` (platform/actions.py) returns. The agent chooses which action types it
tries again: one it keeps final, such as opening something that would mislead an hour late, gets no call here and has no
record. This module says only when, and whether the refusal can ever pass.

It never asks the policy engine about an action: the engine counts each one it lets through, so asking "may I now?"
would take a slot of the cap, and the gate a second. It reads two facts instead, which change nothing: whether the
refusal is for good, and how long the window of the caps per tenant is. Waiting the whole window can be a little late
and is never early for those caps. The try goes through the gate, which can refuse it again. No setting turns on the
engine's other limits (a sliding window, a count per key), so they get the same wait, though one could last longer.

A record is kept in the agent's memory, per tenant, so it outlives a restart. The caps' counts don't: each process has
its own (platform/policy.py), so after a restart the wait can be longer than the cap asks. The memory must have the
tenant's keys loaded, as it has in a cycle: before that, no record is found.

Two cycles of one agent for one tenant at once (a run on request beside the scheduler's) can undo each other: a
``clear`` from one can be written over by ``tell_if_refused_too_long`` in the other, which reads the record and then
writes it, since agent memory has no write that checks what's there first.

Every function takes the time now: nothing here reads the clock.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal, Protocol

from pydantic import AfterValidator, AwareDatetime, BaseModel, ValidationError

from agenttel_server.models.agent import AgentAction
from agenttel_server.platform import policy
from agenttel_server.platform.actions import DENIED_RESULT
from agenttel_server.platform.approval import (
    _NAMES as REGISTERED_NAMES,  # each agent's own, by id (register_executor)
)
from agenttel_server.platform.audit_labels import label_for_actor, plain_form
from agenttel_server.platform.notifications import Alert, notification_service

logger = logging.getLogger(__name__)

# The longest between two tries of an action that keeps failing: what was down may be back, and one try in half an
# hour is no load on it.
FAILURE_BACKOFF_CAP = timedelta(minutes=30)
# How long an action is refused before a person hears of it: a busy hour passes by itself, a day of refusals means the
# cap is too low for what the agent has to do.
REFUSED_TELL_AFTER = timedelta(hours=24)
# The wait after a refusal when no caps per tenant are set, so another limit refused it: the caps' own default window.
DEFAULT_CAP_WINDOW = timedelta(hours=1)

_KEY_PREFIX = "retry_"

# Saved as ISO 8601 in UTC. A time with no zone is refused rather than guessed at.
_UtcTime = Annotated[AwareDatetime, AfterValidator(lambda at: at.astimezone(timezone.utc))]


class RetryRecord(BaseModel):
    """An action to try again: refused, or failed, ``tries`` times in a row since ``first_at``."""

    kind: Literal["refused", "failed"]
    first_at: _UtcTime
    last_at: _UtcTime
    tries: int
    next_at: _UtcTime
    told_at: _UtcTime | None = None  # when a person was told it's still refused; None until then
    action_type: str
    about: str  # the action's description, as last tried


class Memory(Protocol):
    """What a record needs of the agent's memory (agents/memory.py AgentMemory has it)."""

    def get(self, key: str, default: object = None) -> object: ...

    async def set(self, key: str, value: object) -> None: ...


def after_refusal(record: RetryRecord | None, action: AgentAction, now: datetime) -> RetryRecord | None:
    """The record of an action the gate has just returned, when a rate limit refused it: due once the caps' window has
    passed. None when the refusal is for good: there's no trying again, and the caller clears what it had.

    Call it only for a type the agent tries again; one it keeps final gets no call and no record. ``now``: the time
    after the gate returned, not the start of the cycle. Slots the cycle took meanwhile are still counted a window after
    its start, so an earlier time would try too soon.

    An action with any other outcome gives ``record`` back as it was: one only recorded, waiting for a person or run, and
    one the agent's own check refused before policy (actions.RefusedBeforePolicy), which can say denied too but isn't
    the policy's. The caller clears a record it's done with: until then it stays due.
    """
    if action.status != "denied" or action.result != DENIED_RESULT:
        return record
    if policy.refused_for_good(action.action_type):
        return None
    caps = policy.policy_engine.tenant_caps
    window = timedelta(seconds=caps.window_seconds) if caps is not None else DEFAULT_CAP_WINDOW
    return _tried(record, "refused", action, now, lambda tries: window)


def after_failure(
    record: RetryRecord | None, action: AgentAction, now: datetime, *, cycle_started: datetime, cycle: timedelta,
) -> RetryRecord:
    """The record of an action that ran and failed: due in the 1st, 2nd, 4th… cycle after this one (``cycle``: the time
    between the starts of two), then at most ``FAILURE_BACKOFF_CAP`` after this cycle began. Clear it when a try works,
    and the next failure starts at 1.

    ``now``: when the failure was seen. ``cycle_started``: when this cycle began, which the wait is measured from. The
    scheduler (agents/scheduler.py) starts each cycle about ``cycle`` after the one before began, however long that one
    took, so a wait measured from the failure would land a cycle late whenever the action failed partway through.
    Take ``cycle_started`` at the start of every cycle, before the agent reads ``due``: one taken later than ``due`` is
    read in the next cycle makes the try a cycle late again.
    """
    if cycle_started > now:
        raise ValueError("cycle_started is after now: a cycle can't begin after its own failure")
    return _tried(record, "failed", action, now, lambda tries: _backoff(cycle, tries), wait_from=cycle_started)


def _tried(
    record: RetryRecord | None, kind: Literal["refused", "failed"], action: AgentAction, now: datetime,
    wait: Callable[[int], timedelta], *, wait_from: datetime | None = None,
) -> RetryRecord:
    """One more try in ``record``'s row of them, or the first of a new row: a refused action that then fails got past
    the limit, so its refusals are over, and the same for the failures of one that is then refused. The wait runs from
    ``wait_from``, or from ``now`` without one."""
    if record is not None and (record.kind != kind or record.action_type != action.action_type):
        record = None
    tries = record.tries + 1 if record else 1
    return RetryRecord(
        kind=kind,
        first_at=record.first_at if record else now,
        last_at=now,
        tries=tries,
        next_at=(now if wait_from is None else wait_from) + wait(tries),
        told_at=record.told_at if record else None,
        action_type=action.action_type,
        about=action.description,
    )


def _backoff(cycle: timedelta, tries: int) -> timedelta:
    """``cycle`` doubled for each try after the first, up to the cap. It stops doubling there: days of tries would
    otherwise be more than a timedelta holds."""
    wait = cycle
    for _ in range(tries - 1):
        if wait >= FAILURE_BACKOFF_CAP:
            break
        wait *= 2
    return min(wait, FAILURE_BACKOFF_CAP)


def due(record: RetryRecord | None, now: datetime) -> bool:
    """Whether it's time to try the action again. False with no record: nothing is waiting to be tried again (an action
    never tried has none either, and isn't this function's to decide)."""
    return record is not None and now >= record.next_at


async def load(memory: Memory, key: str) -> RetryRecord | None:
    """The record kept under the agent's own ``key`` for the action, such as an alert's dedup key or an id; None for none."""
    stored = memory.get(_KEY_PREFIX + key)
    if stored is None:
        return None
    try:
        return RetryRecord.model_validate(stored)
    except ValidationError:  # raising would fail every cycle that reads it
        logger.warning("Can't read the retry record %s, so its action starts again", key)
        return None


async def save(memory: Memory, key: str, record: RetryRecord) -> None:
    await memory.set(_KEY_PREFIX + key, record.model_dump(mode="json"))


async def clear(memory: Memory, key: str) -> None:
    """The action ran, or is no longer wanted. The key stays, with None: agent memory has no delete."""
    if memory.get(_KEY_PREFIX + key) is not None:
        await memory.set(_KEY_PREFIX + key, None)


async def _still_refused(memory: Memory, key: str, record: RetryRecord) -> RetryRecord | None:
    """``record`` as it's kept now, while it's about the same refusals; None once it's cleared or another began."""
    kept = await load(memory, key)
    same = kept is not None and (kept.kind, kept.first_at) == ("refused", record.first_at)
    return kept if same else None


class RefusedTooLongNotice:
    """The notice that an agent's action is still refused, for the bell (platform.notifications.OwedAlert). At
    ``medium`` it goes to no channel, so it pages nobody. Who has it is the record's ``told_at``, saved before this
    is sent."""

    def __init__(self, memory: Memory, key: str, record: RetryRecord, *, agent_id: str) -> None:
        self._memory = memory
        self._key = key
        self._record = record
        self._alert = Alert(
            subject=_subject(agent_id), body=_body(record), severity="medium", link=f"/agents/{agent_id}",
        )

    def owed(self, to: str) -> Alert | None:
        return self._alert

    async def still_wanted(self, to: str) -> bool:
        """False once the record is cleared: the action ran, or is no longer wanted."""
        return await _still_refused(self._memory, self._key, self._record) is not None

    async def taken(self, to: str) -> bool:
        return await self.still_wanted(to)

    async def not_sent(self, to: str) -> None:
        """Nobody was told after all, so the agent's next look sends it."""
        kept = await _still_refused(self._memory, self._key, self._record)
        if kept is not None:
            await save(self._memory, self._key, kept.model_copy(update={"told_at": None}))


def _subject(agent_id: str) -> str:
    return f"{label_for_actor('agent', agent_id, REGISTERED_NAMES)} has had an action refused for 24 hours"


def _body(record: RetryRecord) -> str:
    since = f"{record.first_at.day} {record.first_at:%b %Y, %H:%M} UTC"
    action = plain_form(record.action_type) or record.action_type.replace("_", " ").replace("-", " ")
    return (
        f"It has tried to {action} since {since}. Each try was over the policy's hourly cap. It keeps trying once an "
        "hour. To let it through, raise the cap in AGENT_ACTION_CAPS."
    )


async def tell_if_refused_too_long(
    memory: Memory, key: str, record: RetryRecord, now: datetime, *, agent_id: str,
) -> RetryRecord | None:
    """Tells a person, once, that the action has been refused for ``REFUSED_TELL_AFTER``: in the current tenant's
    bell. The tries go on at the same spacing until the agent clears the record.

    Call it right after a refusal, with the record ``after_refusal`` gave, once it's saved: before a try, an agent
    that was stopped for a day would say that it had been refused all day. Gives back the record as it's kept from
    here on, None once it's cleared.

    That the person was told is saved before the notice goes, so a process killed or stopped in between loses the notice
    rather than sending it twice. A send that fails or is cancelled takes that back, and the next look sends it: a second
    copy only when the first was saved and its answer lost.
    """
    kept = await _still_refused(memory, key, record)
    if kept is None:  # cleared, or failing by now: not this caller's copy to bring back
        return await load(memory, key)
    if kept.told_at is not None or now - kept.first_at < REFUSED_TELL_AFTER:
        return kept
    told = kept.model_copy(update={"told_at": now.astimezone(timezone.utc)})
    try:
        await save(memory, key, told)
    except Exception as exc:  # the agent's memory keeps its own copy of what it couldn't write, so that's put back
        logger.warning(
            "Couldn't save that a person is told one of %s's actions is still refused, so nobody is: %s",
            agent_id, type(exc).__name__,
        )
        with contextlib.suppress(Exception):
            await save(memory, key, kept)
        return kept
    try:
        await notification_service.send_alert(
            RefusedTooLongNotice(memory, key, told, agent_id=agent_id), recipient="ops-team", event_type="agent_action",
        )
    except Exception as exc:  # the bell was first, and has it or is owed it; this notice goes to no channel
        logger.warning("Couldn't read the tenant's channels for a notice about %s: %s", agent_id, type(exc).__name__)
    return await load(memory, key)
