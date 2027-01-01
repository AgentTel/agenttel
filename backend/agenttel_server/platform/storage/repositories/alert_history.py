"""The alert history: each change of an alert, one row, written once.

One alert's rows, for an agent (``source``) and its key for the alert (``alert_key``):

    source      alert_key             change   channel    changed_at
    slo-agent   pay:critical:<fired>  fired    ''         when it fired       the change itself
    slo-agent   pay:critical:<fired>  fired    slack-1    when slack had it   a notice of it on one channel
    slo-agent   pay:critical:<fired>  cleared  ''         when it cleared

Columns:
    id           a ULID, new for each row
    tenant_id    the tenant in context when it was written
    source       the agent that raised the alert: its agent id. Two agents can't collide on a key
    alert_key    one alert within its source
    change       fired, updated or cleared (models/alert_history.py AlertChange)
    channel      '' for the change itself; a channel id, or in_app, for a notice of it there
    service      the service it's about, '' for none
    severity     its severity, '' for none
    details      what the writer wants kept with it (JSONB)
    cycle_id     the agent cycle that wrote it (platform/agent_cycle.py), NULL outside one
    changed_at   when the change happened
    recorded_at  when the row was written

The key is (tenant_id, source, alert_key, change, channel), unique: the first write of a change wins, and writing
it again, whatever its other fields, changes nothing and returns False. So a restart, a second run or two writers
at once leave one row. A sender can write its channel's row before it sends (False: it was sent, or is being
sent, so don't) or after (True: this is the first time it went), whichever it needs.

Rows go by their own age, ``changed_at``, after RETENTION_ALERT_HISTORY_DAYS (platform/retention.py), as other
tables' rows do: an alert open longer than that loses its ``fired`` row while it's still open.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from ulid import ULID

from agenttel_server.models.alert_history import AlertHistoryEntry

_COLUMNS = "id, source, alert_key, change, channel, service, severity, details, cycle_id, changed_at, recorded_at"


def _details(value: Any) -> dict[str, Any]:
    decoded = json.loads(value) if isinstance(value, str) else value
    return decoded if isinstance(decoded, dict) else {}


def _utc(value: datetime | None) -> datetime | None:
    return None if value is None else value.astimezone(timezone.utc)


class AlertHistoryRepository:
    """The alert_history table, always for one tenant."""

    async def record(self, db: Any, tenant_id: str, entry: AlertHistoryEntry, cycle_id: str | None) -> bool:
        """Write one change. True when this call wrote it, False when it was there already. ``cycle_id`` is the
        running cycle's; the entry's own ``id``, ``cycle_id`` and ``recorded_at`` aren't read."""
        async with db.execute(
            """INSERT INTO alert_history
                 (id, tenant_id, source, alert_key, change, channel, service, severity, details, cycle_id, changed_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?::jsonb, ?, ?)
               ON CONFLICT (tenant_id, source, alert_key, change, channel) DO NOTHING
               RETURNING id""",
            (
                str(ULID()), tenant_id, entry.source, entry.alert_key, entry.change.value, entry.channel,
                entry.service, entry.severity, json.dumps(entry.details, default=str), cycle_id,
                entry.changed_at,
            ),
        ) as cur:
            return await cur.fetchone() is not None

    async def list(
        self,
        db: Any,
        tenant_id: str,
        *,
        source: str | None = None,
        alert_key: str | None = None,
        service: str | None = None,
        since: datetime | None = None,
        limit: int = 200,
    ) -> list[AlertHistoryEntry]:
        """The tenant's rows, newest change first; ``since`` on ``changed_at``."""
        sql = f"SELECT {_COLUMNS} FROM alert_history WHERE tenant_id = ?"
        params: list[object] = [tenant_id]
        for column, value in (("source", source), ("alert_key", alert_key), ("service", service)):
            if value is not None:
                sql += f" AND {column} = ?"
                params.append(value)
        if since is not None:
            sql += " AND changed_at >= ?"
            params.append(since)
        sql += " ORDER BY changed_at DESC, id DESC LIMIT ?"
        params.append(max(0, int(limit)))
        async with db.execute(sql, params) as cur:
            rows = await cur.fetchall()
        return [
            AlertHistoryEntry(
                id=r["id"], source=r["source"], alert_key=r["alert_key"], change=r["change"], channel=r["channel"],
                service=r["service"], severity=r["severity"], details=_details(r["details"]),
                cycle_id=r["cycle_id"], changed_at=_utc(r["changed_at"]), recorded_at=_utc(r["recorded_at"]),
            )
            for r in rows
        ]
