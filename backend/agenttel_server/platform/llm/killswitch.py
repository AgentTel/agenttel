"""LLM Killswitch — fail-fast mechanism for LLM provider failures.

When the LLM API key expires, runs out of budget, gets rate-limited, or
encounters any persistent error, the killswitch activates and all subsequent
LLM calls return instantly with LLMDisabledError (no retries, no circuit
breaker probes, no timeouts).  Agents' existing try/except blocks catch the
error and fall back to heuristics.

After a cooldown one call is let through as a probe; if it works the
killswitch clears, otherwise it trips again. The user can also enter a valid
key in Settings and test it, which clears the killswitch at once.

What the killswitch keeps is safe to show: a reason code (``invalid_key``,
``quota``, ...) and a plain sentence for it. The provider's own error text is
only ever written to the server log.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Coroutine
from datetime import datetime, timedelta, timezone
from typing import Any

from agenttel_server.models.llm_status import FAILURE_MESSAGES, LlmFailureReason

logger = logging.getLogger(__name__)

_SENTENCES = frozenset(FAILURE_MESSAGES.values())


class LLMDisabledError(Exception):
    """Raised when the LLM killswitch is active.

    Agents' existing ``try: llm_call() except: heuristic_fallback()``
    blocks catch this and fall back to heuristics with zero overhead.
    ``reason_code``: why the killswitch paused calls (an ``LlmFailureReason`` value), when it did.
    """

    def __init__(self, reason: str = "LLM disabled", reason_code: str | None = None) -> None:
        self.reason = reason
        self.reason_code = reason_code
        super().__init__(reason)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _known_code(reason_code: object) -> LlmFailureReason:
    try:
        return LlmFailureReason(reason_code)
    except ValueError:
        return LlmFailureReason.OTHER


def _plain_reason(reason_code: object, reason: str) -> tuple[str, str]:
    """``(reason code, sentence)`` as they are kept: a known code, and one of the sentences we wrote.

    Anyone signed in reads the sentence, on every tenant, and it goes out in the
    llm_disabled event. So text a caller or an older row hands over isn't kept, whatever
    its source: the sentence for its code is.
    """
    code = _known_code(reason_code)
    return code.value, reason if reason in _SENTENCES else FAILURE_MESSAGES[code]


class LLMKillswitch:
    """Singleton that gates all LLM calls behind a single boolean flag.

    - ``trip(reason_code, message)`` — sets the flag at once (no I/O); the
      caller persists and broadcasts with ``_persist_and_broadcast``
    - ``disable(message)`` / ``enable()`` — set or clear, persist, broadcast
    - ``is_disabled`` — the call gate: instant bool check (no I/O) that hands
      out the cooldown probe, so only code about to call the provider reads it
    - ``status()`` — the same state for display; never consumes the probe
    """

    # After this many seconds, the killswitch allows a single probe call
    # through. If the probe succeeds the resilience layer calls note_success()
    # and the killswitch clears; if it fails it trips again.
    COOLDOWN_SECONDS: float = 300.0  # 5 minutes

    def __init__(self) -> None:
        self._disabled: bool = False
        self._reason: str = ""  # plain sentence, safe to show
        self._reason_code: str | None = None  # LlmFailureReason value
        self._disabled_at: datetime | None = None  # the last failed try
        self._first_failed_at: datetime | None = None  # start of this outage
        self._probing: bool = False  # the cooldown let one call through
        self._background: set[asyncio.Task] = set()  # what persist_in_background started

    # -- Public properties ---------------------------------------------------

    @property
    def is_disabled(self) -> bool:
        """The call gate. Consumes the cooldown probe: read it only before a provider call."""
        if not self._disabled:
            return False
        # Auto-recovery: after COOLDOWN_SECONDS, allow a single probe through.
        if self._disabled_at is not None:
            elapsed = (datetime.now(timezone.utc) - self._disabled_at).total_seconds()
            if elapsed >= self.COOLDOWN_SECONDS:
                logger.info(
                    "LLM killswitch cooldown elapsed (%.0fs), allowing probe call",
                    elapsed,
                )
                # Reset to allow exactly one probe. If it fails, resilience.py
                # trips the killswitch again with a fresh timestamp; the
                # outage's start (first_failed_at) is kept.
                self._disabled = False
                self._reason = ""
                self._reason_code = None
                self._probing = True
                return False
        return True

    @property
    def reason(self) -> str:
        """Why it tripped, as one plain sentence (never the provider's error text)."""
        return self._reason

    @property
    def reason_code(self) -> str | None:
        return self._reason_code

    @property
    def disabled_at(self) -> datetime | None:
        return self._disabled_at

    @property
    def first_failed_at(self) -> datetime | None:
        return self._first_failed_at

    @property
    def last_try_at(self) -> datetime | None:
        """The last failed try: the time the killswitch last tripped."""
        return self._disabled_at

    @property
    def next_try_at(self) -> datetime | None:
        """When the cooldown ends and one call is tried again; None when not disabled."""
        if not self._disabled or self._disabled_at is None:
            return None
        return self._disabled_at + timedelta(seconds=self.COOLDOWN_SECONDS)

    def status(self) -> dict:
        """The state for display. No side effects: it never consumes the cooldown probe."""
        disabled = self._disabled
        return {
            "disabled": disabled,
            "reason": self._reason if disabled else "",
            "reason_code": self._reason_code if disabled else None,
            "disabled_at": _iso(self._disabled_at),
            "first_failed_at": _iso(self._first_failed_at) if disabled else None,
            "last_try_at": _iso(self._disabled_at) if disabled else None,
            "next_try_at": _iso(self.next_try_at),
        }

    # -- State transitions ---------------------------------------------------

    def trip(self, reason_code: str, message: str) -> None:
        """Disable at once, in memory. The caller persists and broadcasts.

        A trip during an outage (while disabled, or by the cooldown probe)
        keeps the outage's first_failed_at; a new outage starts it.
        """
        now = datetime.now(timezone.utc)
        if not (self._disabled or self._probing) or self._first_failed_at is None:
            self._first_failed_at = now
        self._disabled = True
        self._probing = False
        self._reason_code, self._reason = _plain_reason(reason_code, message)
        self._disabled_at = now

    def note_success(self) -> None:
        """A provider call worked. Ends the outage; a successful probe clears the stored state too."""
        if self._disabled:
            return  # a call that started before the trip; the trip stands
        was_probing = self._probing
        self._probing = False
        self._first_failed_at = None
        self._reason_code = None
        if was_probing:
            self._disabled_at = None
            logger.info("LLM killswitch cleared: the probe call succeeded")
            # No running loop (a sync caller): the stored state clears on the next enable().
            with contextlib.suppress(RuntimeError):
                self._in_background(self._persist_and_broadcast_enabled())

    async def disable(self, reason: str, *, reason_code: str = "other") -> None:
        """Activate the killswitch.  All subsequent LLM calls fail instantly.

        Shown to users: one of the plain sentences. Any other ``reason`` is replaced by
        the sentence for ``reason_code``, and neither goes in the log unchecked.
        """
        if self._disabled:
            return  # already disabled, no-op

        self.trip(reason_code, reason)

        logger.error(
            "LLM killswitch ACTIVATED (%s) — agents are running on heuristics only: %s",
            self._reason_code,
            self._reason,
        )
        await self._persist_and_broadcast()

    async def enable(self) -> None:
        """Deactivate the killswitch.  LLM calls resume normally."""
        if not (self._disabled or self._probing or self._first_failed_at is not None):
            return  # already enabled, no-op

        old_reason = self._reason
        self.reset()

        logger.info("LLM killswitch DEACTIVATED (was: %s)", old_reason or "probing")
        await self._persist_and_broadcast_enabled()

    def reset(self) -> None:
        """Clear all state in memory (no persistence; tests use it directly)."""
        self._disabled = False
        self._reason = ""
        self._reason_code = None
        self._disabled_at = None
        self._first_failed_at = None
        self._probing = False

    def _in_background(self, work: Coroutine[Any, Any, None]) -> None:
        """Run ``work`` as a task that is kept until it ends (the loop holds only a weak reference). ``RuntimeError`` with no running loop."""
        try:
            task = asyncio.get_running_loop().create_task(work)
        except RuntimeError:
            work.close()
            raise
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    def persist_in_background(self) -> None:
        """After ``trip``: persist and broadcast without making the caller wait."""
        self._in_background(self._persist_and_broadcast())

    async def settled(self) -> None:
        """Wait for what ``persist_in_background`` started, so nothing writes the shared row later."""
        while self._background:
            await asyncio.gather(*self._background, return_exceptions=True)
            # A finished task leaves the set by a done callback, and a gather of finished
            # tasks completes without giving the loop a turn: without this it spins for good.
            await asyncio.sleep(0)

    async def _persist_and_broadcast(self) -> None:
        """Persist to DB and broadcast the WS event, after the flag has been set synchronously."""
        try:
            await self._persist_to_db()
        except Exception:
            logger.debug("Failed to persist killswitch state to DB", exc_info=True)

        try:
            await self._broadcast_event("llm_disabled", {
                "reason": self._reason,
                "reason_code": self._reason_code,
                "disabled_at": _iso(self._disabled_at),
                "next_try_at": _iso(self.next_try_at),
            })
        except Exception:
            logger.debug("Failed to broadcast killswitch event", exc_info=True)

    async def _persist_and_broadcast_enabled(self) -> None:
        try:
            await self._persist_to_db()
        except Exception:
            logger.debug("Failed to persist killswitch state to DB", exc_info=True)

        try:
            await self._broadcast_event("llm_enabled", {})
        except Exception:
            logger.debug("Failed to broadcast killswitch event", exc_info=True)

    # -- DB persistence ------------------------------------------------------

    async def load_from_db(self, db: object) -> None:
        """Restore killswitch state on startup.

        ``db`` is an AsyncpgPoolWrapper (or compatible) that supports
        ``.execute()`` returning a cursor with ``.fetchone()``.
        """
        try:
            result = await db.execute(  # type: ignore[union-attr]
                "SELECT disabled, reason, disabled_at, reason_code, first_failed_at "
                "FROM llm_killswitch WHERE id = 1",
            )
            row = await result.fetchone()
            if row is not None:
                self._disabled = bool(row[0])
                self._reason = row[1] or ""
                self._disabled_at = _as_datetime(row[2])
                self._reason_code = row[3] or None
                self._first_failed_at = _as_datetime(row[4])
                self._probing = False

                raw_text_kept = not self._disabled and bool(self._reason)  # nothing shows it, but it stays in Postgres
                if not self._disabled:
                    self._reason = ""
                if raw_text_kept or (self._disabled and (self._reason_code is None or self._reason not in _SENTENCES)):
                    # Saved before reason codes, or by a caller that passed raw text: the
                    # reason column may hold the provider's error. Keep only a plain sentence.
                    if self._disabled:
                        if self._reason_code is None:
                            from agenttel_server.platform.llm.resilience import classify_llm_error

                            self._reason_code, self._reason = classify_llm_error(RuntimeError(self._reason))
                        self._reason_code, self._reason = _plain_reason(self._reason_code, self._reason)
                        self._first_failed_at = self._first_failed_at or self._disabled_at
                    # And write it back: that text can echo the API key, and shouldn't stay in Postgres.
                    try:
                        await self._persist_to_db()
                    except Exception as exc:
                        logger.warning("Could not rewrite the stored LLM killswitch reason: %s", type(exc).__name__)

                if self._disabled:
                    logger.warning(
                        "LLM killswitch loaded from DB: DISABLED (reason=%s)",
                        self._reason_code,
                    )
                else:
                    logger.info("LLM killswitch loaded from DB: enabled")
        except Exception:
            logger.debug("Could not load killswitch state from DB", exc_info=True)

    async def _persist_to_db(self) -> None:
        """Upsert killswitch state to the single-row DB table."""
        from agenttel_server.data.storage import storage

        now = datetime.now(timezone.utc)
        if self._disabled:
            await storage.db.execute(
                """UPDATE llm_killswitch
                   SET disabled = true,
                       reason = $1,
                       disabled_at = $2,
                       reason_code = $3,
                       first_failed_at = $4
                   WHERE id = 1""",
                (self._reason, self._disabled_at or now, self._reason_code,
                 self._first_failed_at or self._disabled_at or now),
            )
        else:
            await storage.db.execute(
                """UPDATE llm_killswitch
                   SET disabled = false,
                       reason = '',
                       disabled_at = NULL,
                       reason_code = NULL,
                       first_failed_at = NULL,
                       enabled_at = $1
                   WHERE id = 1""",
                (now,),
            )
        await storage.db.commit()

    # -- WebSocket broadcast -------------------------------------------------

    async def _broadcast_event(self, event_type: str, data: dict) -> None:
        """Broadcast to ALL connected WebSocket clients (cross-tenant)."""
        from agenttel_server.ws.events import event_bus

        await event_bus.publish(event_type, data, broadcast=True)


def _as_datetime(raw: object) -> datetime | None:
    if not raw:
        return None
    if isinstance(raw, datetime):
        return raw
    return datetime.fromisoformat(str(raw))


# ---------------------------------------------------------------------------
# Module-level singleton
# ---------------------------------------------------------------------------

_killswitch = LLMKillswitch()


def get_killswitch() -> LLMKillswitch:
    """Return the global LLMKillswitch singleton."""
    return _killswitch
