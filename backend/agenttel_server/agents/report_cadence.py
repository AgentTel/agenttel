"""When an agent's periodic report is due: at most once an hour, or at once
when what it reports on changed (a zone change, a new SLO, a breach).

    state now == state at the last report, under an hour since ──▶ no report
    state changed ─────────────────────────────────────────────────▶ report
    an hour or more since the last report ─────────────────────────▶ report

Reports used to go out every 10 loops (about 5 minutes), flooding the
activity feed with copies of the same report. The last report's time and
state are kept in the agent's memory (per tenant), so a restart doesn't bring
the next one early. The state is what the report said (SLO ids, zones,
breaches), not burn or baseline history.

``state`` must be JSON-shaped (dicts, sorted lists, strings): it is compared
with the copy read back from memory.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Protocol

REPORT_EVERY = timedelta(hours=1)
LAST_REPORT_KEY = "last_report"


class _Memory(Protocol):
    def get(self, key: str, default: object = None) -> object: ...

    async def set(self, key: str, value: object) -> None: ...


def utcnow() -> datetime:
    """The clock reports are timed by (tests replace it)."""
    return datetime.now(timezone.utc)


def report_due(memory: _Memory, state: dict, every: timedelta = REPORT_EVERY) -> bool:
    """True when the agent should report now (module docstring)."""
    last = memory.get(LAST_REPORT_KEY)
    if not isinstance(last, dict):
        return True
    try:
        at = datetime.fromisoformat(str(last.get("at")))
    except ValueError:
        return True
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return utcnow() - at >= every or last.get("state") != state


async def mark_reported(memory: _Memory, state: dict) -> None:
    """Remember that a report on ``state`` went out now."""
    await memory.set(LAST_REPORT_KEY, {"at": utcnow().isoformat(), "state": state})
