"""The SLO agent's burn-rate alerts in the alert history (platform/storage/repositories/alert_history.py).

    SLO_BURN_ALERT_FIRED for <slo>:<severity> ──▶ a ``fired`` row, changed_at its fired_at
    SLO_BURN_CLEARED for the same alert ─────────▶ a ``cleared`` row, changed_at its cleared_at

Each row is written just before its event goes out, so a subscriber that reads the history when the event reaches
it finds the row. The key is ``<slo_id>:<severity>:<fired_at>``: a severity that changes is another alert, and an
alert raised again while it burns keeps its fired_at, so it's the same one. A write that fails is logged and
nothing else changes: the audit row, the event and the notices go as they would.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import datetime

from agenttel_server.models.alert_history import AlertChange, AlertHistoryEntry
from agenttel_server.platform.storage import storage

logger = logging.getLogger(__name__)

__all__ = ["AlertChange", "burn_alert_key", "record_burn_change"]


def burn_alert_key(slo_id: object, severity: object, fired_at: object) -> str:
    """One burn-rate alert of an SLO: its severity and when it first fired."""
    return f"{slo_id}:{severity}:{fired_at}"


async def record_burn_change(agent_id: str, change: AlertChange, data: Mapping[str, object]) -> None:
    """A burn event's change (``BurnAlertFired`` or ``BurnCleared`` data) in the alert history, once."""
    try:
        at = data["fired_at"] if change is AlertChange.FIRED else data["cleared_at"]
        await storage.record_alert_change(AlertHistoryEntry(
            source=agent_id,
            alert_key=burn_alert_key(data["slo_id"], data["severity"], data["fired_at"]),
            change=change,
            service=str(data.get("service") or ""),
            severity=str(data["severity"]),
            details=dict(data),
            changed_at=datetime.fromisoformat(str(at)),
        ))
    except Exception as exc:
        logger.warning("Agent %s: the %s burn alert wasn't kept in the history: %s", agent_id, change.value,
                       type(exc).__name__)
