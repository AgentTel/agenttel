"""A request for approval, on its way to the bell and to every channel the tenant has on.

    create_request ──▶ saved, nobody has it ──▶ send_alert ──▶ the bell, and each channel on its own
    sweep_loop, every 30 s ──▶ each request still waiting ──▶ send_alert ──▶ whoever is owed it by now
                          └──▶ each approved request with no outcome saved, past its window ──▶ marked unknown
                               (approval.mark_outcomes_unknown), never run again

    taken       the channel is put down as having it before it's sent, in one write that only one sender gets
    not_sent    it's owed it again, after the wait a burn alert has (``due_again``)
    answered    approved, rejected or closed: no write puts anyone down any more, and what was still in line, or
                between two tries, looks once more before it goes

Who has a request is on the request itself (approvals.handed), so it outlives a restart, and a second process sending
the same one sends no second copy. A process killed in the middle of a send leaves that channel down as having it. A
channel added, or turned on, while the request waits was never sent it, so it gets it too. A request saved before
requests went to channels has no such record, and stays in the app.

The words are the bell's: the request's own description, who asks and the risk.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone

from agenttel_server.data.storage import storage
from agenttel_server.models.approval import ApprovalRequest, ApprovalStatus, HandoverRecord
from agenttel_server.platform.approval import asking, mark_outcomes_unknown
from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.platform.notifications import (
    Alert,
    due_again,
    inbox_severity,
    notification_service,
)

logger = logging.getLogger(__name__)

_SWEEP_SECONDS = 30
# A channel that stays down waits longer each time, at most this long, and is tried at the first sweep after that.
_LONGEST_WAIT = timedelta(minutes=2)
# A miss the database didn't take is written again after this, then after twice as long each time, up to the longest.
_WRITE_AGAIN_SECONDS, _LONGEST_WRITE_WAIT = 1.0, 60.0
_LINK = "/decisions"
_writing_misses: set[asyncio.Task[None]] = set()  # the only reference to each


class ApprovalDelivery:
    """One request on its way out (``platform.notifications.OwedAlert``). ``handed``: who has it, as it was read."""

    def __init__(self, request: ApprovalRequest, handed: Mapping[str, HandoverRecord], *, asked_by: str | None = None) -> None:
        self._request = request
        self._handed = handed
        self._asked_by = asked_by
        self._now = datetime.now(timezone.utc)
        self._taken: set[str] = set()

    def owed(self, to: str) -> Alert | None:
        record = self._handed.get(to)
        if record is not None:
            missed_at = record["missed_at"]
            if missed_at is None or not due_again(
                self._request.created_at, datetime.fromisoformat(missed_at), self._now, _LONGEST_WAIT,
            ):
                return None
        return Alert(
            subject=self._request.description, body=asking(self._request.agent_id, self._request.risk_level, self._asked_by),
            severity=inbox_severity(self._request.risk_level), link=_LINK,
        )

    async def taken(self, to: str) -> bool:
        """False too when the write fails: whether anyone else has it isn't known. The sweep tries again, unless
        the write was made and only its answer was lost."""
        write = asyncio.ensure_future(storage.take_handover(self._request.id, to, self._handed.get(to)))
        try:
            took = await asyncio.shield(write)
        except asyncio.CancelledError:  # the server is stopping: not_sent undoes the write, if it was this one's
            with contextlib.suppress(Exception):
                if await write:
                    self._taken.add(to)
            raise
        except Exception as exc:
            logger.warning("Couldn't put %s down as having a request for approval: %s", to, type(exc).__name__)
            return False
        if took:
            self._taken.add(to)
        return took

    async def still_wanted(self, to: str) -> bool:
        request = await storage.get_approval(self._request.id)
        return request is not None and request.status == ApprovalStatus.PENDING

    async def not_sent(self, to: str) -> None:
        if to not in self._taken:  # another sender has it, and its record isn't this one's to change
            return
        at = datetime.now(timezone.utc)
        try:
            await storage.missed_handover(self._request.id, to, at)
        except Exception as exc:  # the record says it has it, and nothing would send it again
            logger.warning("Couldn't put %s down as missing a request for approval, trying again: %s", to, type(exc).__name__)
            task = asyncio.create_task(_write_miss(self._request.id, to, at))
            _writing_misses.add(task)
            task.add_done_callback(_writing_misses.discard)


async def _write_miss(approval_id: str, to: str, at: datetime) -> None:
    """Until the database takes it, or the process stops."""
    wait = _WRITE_AGAIN_SECONDS
    while True:
        await asyncio.sleep(wait)
        try:
            return await storage.missed_handover(approval_id, to, at)
        except Exception:  # said once, by not_sent
            wait = min(wait * 2, _LONGEST_WRITE_WAIT)


async def send(request: ApprovalRequest, handed: Mapping[str, HandoverRecord], *, asked_by: str | None = None) -> None:
    """The request, to whoever is owed it. ``handed``: who has it, as it's saved."""
    await notification_service.send_alert(
        ApprovalDelivery(request, handed, asked_by=asked_by), recipient="approvers", event_type="approval", every_channel=True,
    )


async def send_owed() -> None:
    """Each of the current tenant's requests still waiting on a person, to whoever is owed it."""
    from agenttel_server.platform.approval import (
        waiting_handovers,  # approval.py sends through here
    )

    for waiting in await waiting_handovers():
        await send(waiting.request, waiting.handed, asked_by=waiting.asked_by)


async def sweep_once() -> None:
    """``send_owed`` and ``mark_outcomes_unknown`` for every active tenant. Each that fails is left for the next sweep,
    and doesn't stop the other, or the other tenants."""
    caller = get_tenant_id()
    try:
        for tenant_id in await storage.list_active_tenant_ids():
            set_tenant_id(tenant_id)
            try:
                await send_owed()
            except Exception as exc:  # only the type: an error reading a channel can quote its config
                logger.warning("Requests for approval not sent again for tenant %s: %s", tenant_id, type(exc).__name__)
            try:
                await mark_outcomes_unknown()
            except Exception as exc:
                logger.warning("Approved requests with no outcome not marked for tenant %s: %s", tenant_id, type(exc).__name__)
    except Exception as exc:
        logger.warning("Requests for approval not sent again: %s", type(exc).__name__)
    finally:
        set_tenant_id(caller)


async def sweep_loop() -> None:
    """Worker: every ``_SWEEP_SECONDS``, sends each waiting request to whoever is still owed it, and marks each approved
    request whose run saved no outcome in time "unknown"."""
    while True:
        await sweep_once()
        await asyncio.sleep(_SWEEP_SECONDS)
