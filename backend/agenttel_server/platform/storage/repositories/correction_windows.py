"""SLO correction window repository — time ranges left out of an SLO's budget."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from agenttel_server.models.slo import CorrectionWindow

_COLUMNS = "id, slo_id, start_at, end_at, reason, created_by, created_at"
# An SLO's windows overlapping [start, end): starting before its end and ending after its start.
# Parameters: tenant, SLO, end, start. The check before a save and the list over a range share it.
_OVERLAPPING = "tenant_id = ? AND slo_id = ? AND start_at < ? AND end_at > ?"


def _window(row: Any) -> CorrectionWindow:
    return CorrectionWindow(
        id=row[0], slo_id=row[1], start=row[2], end=row[3],
        reason=row[4], created_by=row[5], created_at=row[6],
    )


class CorrectionWindowRepository:
    """Create, list and delete an SLO's correction windows, per tenant."""

    async def create(self, db: Any, tenant_id: str, window: CorrectionWindow) -> None:
        await db.execute(
            """INSERT INTO slo_correction_windows
                 (id, tenant_id, slo_id, start_at, end_at, reason, created_by, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                window.id, tenant_id, window.slo_id, window.start, window.end,
                window.reason, window.created_by, window.created_at,
            ),
        )
        await db.commit()

    async def create_if_free(self, tx: Any, tenant_id: str, window: CorrectionWindow) -> bool:
        """In the caller's transaction: hold the SLO's lock until it ends, so a second request
        sees this window saved before it checks for an overlap. A constraint can't do this,
        since rows saved before this check may already overlap."""
        await tx.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(?, 0))", (f"correction_windows/{tenant_id}/{window.slo_id}",),
        )
        if await self.overlaps(tx, tenant_id, window.slo_id, window.start, window.end):
            return False
        await self.create(tx, tenant_id, window)
        return True

    async def delete(self, db: Any, tenant_id: str, slo_id: str, window_id: str) -> CorrectionWindow | None:
        """Delete this SLO's window for good and return it; None when there's no such window here."""
        async with db.execute(
            f"DELETE FROM slo_correction_windows WHERE tenant_id = ? AND slo_id = ? AND id = ? RETURNING {_COLUMNS}",
            (tenant_id, slo_id, window_id),
        ) as cur:
            row = await cur.fetchone()
        return None if row is None else _window(row)

    async def list(
        self, db: Any, tenant_id: str, slo_id: str, ending_after: datetime | None = None,
    ) -> list[CorrectionWindow]:
        """An SLO's windows, oldest first; optionally only those ending after a time."""
        sql = f"SELECT {_COLUMNS} FROM slo_correction_windows WHERE tenant_id = ? AND slo_id = ?"
        params: list[object] = [tenant_id, slo_id]
        if ending_after is not None:
            sql += " AND end_at >= ?"
            params.append(ending_after)
        async with db.execute(sql + " ORDER BY start_at", params) as cur:
            rows = await cur.fetchall()
        return [_window(r) for r in rows]

    async def list_ending_after(self, db: Any, tenant_id: str, ending_after: datetime) -> list[CorrectionWindow]:
        """Every SLO's windows ending after a time, oldest first: one query per agent run."""
        sql = (
            f"SELECT {_COLUMNS} FROM slo_correction_windows"
            " WHERE tenant_id = ? AND end_at >= ? ORDER BY start_at"
        )
        async with db.execute(sql, [tenant_id, ending_after]) as cur:
            rows = await cur.fetchall()
        return [_window(r) for r in rows]

    async def list_overlapping(
        self, db: Any, tenant_id: str, slo_id: str, start: datetime, end: datetime,
    ) -> list[CorrectionWindow]:
        """An SLO's windows overlapping [start, end), however long ago they ended, oldest first."""
        async with db.execute(
            f"SELECT {_COLUMNS} FROM slo_correction_windows WHERE {_OVERLAPPING} ORDER BY start_at",
            (tenant_id, slo_id, end, start),
        ) as cur:
            rows = await cur.fetchall()
        return [_window(r) for r in rows]

    async def overlaps(
        self, db: Any, tenant_id: str, slo_id: str, start: datetime, end: datetime,
    ) -> bool:
        async with db.execute(
            f"SELECT 1 FROM slo_correction_windows WHERE {_OVERLAPPING} LIMIT 1",
            (tenant_id, slo_id, end, start),
        ) as cur:
            return await cur.fetchone() is not None
