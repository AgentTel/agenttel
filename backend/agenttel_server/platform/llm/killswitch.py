"""LLM Killswitch — fail-fast mechanism for LLM provider failures.

When the LLM API key expires, runs out of budget, gets rate-limited, or
encounters any persistent error, the killswitch activates and all subsequent
LLM calls return instantly with LLMDisabledError (no retries, no circuit
breaker probes, no timeouts).  Agents' existing try/except blocks catch the
error and fall back to heuristics.

The user must go to Settings, enter a valid API key, test it, and explicitly
re-enable LLM calls.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

logger = logging.getLogger(__name__)


class LLMDisabledError(Exception):
    """Raised when the LLM killswitch is active.

    Agents' existing ``try: llm_call() except: heuristic_fallback()``
    blocks catch this and fall back to heuristics with zero overhead.
    """

    def __init__(self, reason: str = "LLM disabled") -> None:
        self.reason = reason
        super().__init__(reason)


class LLMKillswitch:
    """Singleton that gates all LLM calls behind a single boolean flag.

    - ``disable(reason)`` — sets flag, persists to DB, broadcasts WS event
    - ``enable()`` — clears flag, persists to DB, broadcasts WS event
    - ``is_disabled`` — instant bool check (no I/O), with auto-recovery cooldown
    """

    # After this many seconds, the killswitch allows a single probe call
    # through. If the probe succeeds the killswitch is re-enabled automatically
    # (via CircuitBreaker.on_success -> ResilientProvider success path).
    COOLDOWN_SECONDS: float = 300.0  # 5 minutes

    def __init__(self) -> None:
        self._disabled: bool = False
        self._reason: str = ""
        self._disabled_at: datetime | None = None

    # -- Public properties ---------------------------------------------------

    @property
    def is_disabled(self) -> bool:
        if not self._disabled:
            return False
        # Auto-recovery: after COOLDOWN_SECONDS, allow a single probe through.
        # If the call succeeds, ResilientLLMProvider will re-enable the killswitch.
        if self._disabled_at is not None:
            elapsed = (datetime.now(timezone.utc) - self._disabled_at).total_seconds()
            if elapsed >= self.COOLDOWN_SECONDS:
                logger.info(
                    "LLM killswitch cooldown elapsed (%.0fs), allowing probe call",
                    elapsed,
                )
                # Reset to allow exactly one probe. If it fails, resilience.py
                # will re-trip the killswitch with a fresh timestamp.
                self._disabled = False
                self._reason = ""
                return False
        return True

    @property
    def reason(self) -> str:
        return self._reason

    @property
    def disabled_at(self) -> datetime | None:
        return self._disabled_at

    def status(self) -> dict:
        return {
            "disabled": self._disabled,
            "reason": self._reason,
            "disabled_at": self._disabled_at.isoformat() if self._disabled_at else None,
        }

    # -- State transitions ---------------------------------------------------

    async def disable(self, reason: str) -> None:
        """Activate the killswitch.  All subsequent LLM calls fail instantly."""
        if self._disabled:
            return  # already disabled, no-op

        self._disabled = True
        self._reason = reason
        self._disabled_at = datetime.now(timezone.utc)

        logger.error(
            "LLM killswitch ACTIVATED — agents are running on heuristics only: %s",
            reason,
        )

        # Persist to DB (fire-and-forget, best-effort)
        try:
            await self._persist_to_db()
        except Exception:
            logger.debug("Failed to persist killswitch state to DB", exc_info=True)

        # Broadcast to all WebSocket clients
        try:
            await self._broadcast_event("llm_disabled", {
                "reason": reason,
                "disabled_at": self._disabled_at.isoformat(),
            })
        except Exception:
            logger.debug("Failed to broadcast killswitch event", exc_info=True)

    async def enable(self) -> None:
        """Deactivate the killswitch.  LLM calls resume normally."""
        if not self._disabled:
            return  # already enabled, no-op

        self._disabled = False
        old_reason = self._reason
        self._reason = ""
        self._disabled_at = None

        logger.info("LLM killswitch DEACTIVATED (was: %s)", old_reason)

        # Persist to DB
        try:
            await self._persist_to_db()
        except Exception:
            logger.debug("Failed to persist killswitch state to DB", exc_info=True)

        # Broadcast to all WebSocket clients
        try:
            await self._broadcast_event("llm_enabled", {})
        except Exception:
            logger.debug("Failed to broadcast killswitch event", exc_info=True)

    def reset(self) -> None:
        """Hard-reset (for tests only)."""
        self._disabled = False
        self._reason = ""
        self._disabled_at = None

    async def _persist_and_broadcast(self, reason: str) -> None:
        """Async helper: persist to DB and broadcast WS event.

        Called as a fire-and-forget task from resilience.py after the
        killswitch flag has already been set synchronously.
        """
        try:
            await self._persist_to_db()
        except Exception:
            logger.debug("Failed to persist killswitch state to DB", exc_info=True)

        try:
            await self._broadcast_event("llm_disabled", {
                "reason": reason,
                "disabled_at": self._disabled_at.isoformat() if self._disabled_at else None,
            })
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
                "SELECT disabled, reason, disabled_at FROM llm_killswitch WHERE id = 1",
            )
            row = await result.fetchone()
            if row is not None:
                self._disabled = bool(row[0])
                self._reason = row[1] or ""
                disabled_at_raw = row[2]
                if disabled_at_raw:
                    if isinstance(disabled_at_raw, datetime):
                        self._disabled_at = disabled_at_raw
                    else:
                        self._disabled_at = datetime.fromisoformat(str(disabled_at_raw))
                else:
                    self._disabled_at = None

                if self._disabled:
                    logger.warning(
                        "LLM killswitch loaded from DB: DISABLED (reason=%s)",
                        self._reason,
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
                       disabled_at = $2
                   WHERE id = 1""",
                (self._reason, self._disabled_at or now),
            )
        else:
            await storage.db.execute(
                """UPDATE llm_killswitch
                   SET disabled = false,
                       reason = '',
                       disabled_at = NULL,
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


# ---------------------------------------------------------------------------
# Module-level singleton
# ---------------------------------------------------------------------------

_killswitch = LLMKillswitch()


def get_killswitch() -> LLMKillswitch:
    """Return the global LLMKillswitch singleton."""
    return _killswitch
