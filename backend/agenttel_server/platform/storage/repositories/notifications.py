"""Notification channels and history CRUD repository."""

from __future__ import annotations

import json
from typing import Any

from agenttel_server.models.notification import NotificationChannel, NotificationRecord
from agenttel_server.platform.storage.tenant_rows import refuse_another_tenants_row

# Allowed sort columns -- used to prevent SQL injection
_CHANNEL_SORT_COLUMNS = {"id", "channel_type", "enabled", "created_at"}
_HISTORY_SORT_COLUMNS = {"id", "channel_type", "recipient", "status", "created_at"}


def _order_clause(
    allowed: set[str],
    sort_by: str | None,
    sort_order: str,
    default_sort: str,
) -> str:
    if sort_by and sort_by in allowed:
        direction = "ASC" if sort_order.lower() == "asc" else "DESC"
        return f"ORDER BY {sort_by} {direction}"
    return f"ORDER BY {default_sort}"


class NotificationRepository:
    """Notification channel and history CRUD operations."""

    # ------------------------------------------------------------------
    # Notification channels
    # ------------------------------------------------------------------

    async def save_channel(
        self, db: Any, tenant_id: str, channel: NotificationChannel
    ) -> None:
        """Insert or update the tenant's channel. An id another tenant's channel has writes
        nothing and raises AnotherTenantsRowError (platform/storage/tenant_rows.py)."""
        # The last Test is kept only by record_channel_test, so an edit saved
        # while a Test runs doesn't put back the one before it.
        async with db.execute(
            """INSERT INTO notification_channels
                 (id, tenant_id, channel_type, enabled, config, created_at, last_test_status, last_test_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                 channel_type=excluded.channel_type,
                 enabled=excluded.enabled,
                 config=excluded.config
               WHERE notification_channels.tenant_id = excluded.tenant_id""",
            (
                channel.id,
                tenant_id,
                channel.channel_type,
                1 if channel.enabled else 0,
                json.dumps(channel.config),
                channel.created_at,
                channel.last_test_status,
                channel.last_test_at,
            ),
        ) as cur:
            written = cur.rowcount
        await db.commit()
        await refuse_another_tenants_row(db, written, "notification_channels", channel.id, tenant_id)

    async def record_channel_test(
        self, db: Any, tenant_id: str, channel_id: str, status: str, tested_at: str,
    ) -> bool:
        async with db.execute(
            """UPDATE notification_channels SET last_test_status = ?, last_test_at = ?
               WHERE tenant_id = ? AND id = ?""",
            (status, tested_at, tenant_id, channel_id),
        ) as cur:
            updated = cur.rowcount > 0
        await db.commit()
        return updated

    async def list_channels(
        self,
        db: Any,
        tenant_id: str,
        *,
        channel_type: str | None = None,
        enabled: bool | None = None,
        limit: int | None = None,
        offset: int = 0,
        sort_by: str | None = None,
        sort_order: str = "desc",
    ) -> list[NotificationChannel]:
        where_parts: list[str] = ["tenant_id = ?"]
        params: list[object] = [tenant_id]
        if channel_type:
            where_parts.append("channel_type = ?")
            params.append(channel_type)
        if enabled is not None:
            where_parts.append("enabled = ?")
            params.append(1 if enabled else 0)
        where_clause = "WHERE " + " AND ".join(where_parts)
        order = _order_clause(
            _CHANNEL_SORT_COLUMNS, sort_by, sort_order, "created_at ASC"
        )
        sql = f"SELECT * FROM notification_channels {where_clause} {order}"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])
        async with db.execute(sql, params) as cur:
            rows = await cur.fetchall()
        return [self._row_to_channel(r) for r in rows]

    async def list_email_channels_all_tenants(self, db: Any) -> list[tuple[str, NotificationChannel]]:
        """Every tenant's email channels, for the check at startup: never for an answer to anyone."""
        async with db.execute("SELECT * FROM notification_channels WHERE channel_type = 'email'") as cur:
            rows = await cur.fetchall()
        return [(r["tenant_id"], self._row_to_channel(r)) for r in rows]

    async def count_channels(
        self,
        db: Any,
        tenant_id: str,
        *,
        channel_type: str | None = None,
        enabled: bool | None = None,
    ) -> int:
        where_parts: list[str] = ["tenant_id = ?"]
        params: list[object] = [tenant_id]
        if channel_type:
            where_parts.append("channel_type = ?")
            params.append(channel_type)
        if enabled is not None:
            where_parts.append("enabled = ?")
            params.append(1 if enabled else 0)
        where_clause = "WHERE " + " AND ".join(where_parts)
        sql = f"SELECT COUNT(*) FROM notification_channels {where_clause}"
        async with db.execute(sql, params) as cur:
            row = await cur.fetchone()
        return row[0] if row else 0

    async def get_channel(
        self, db: Any, tenant_id: str, channel_id: str
    ) -> NotificationChannel | None:
        async with db.execute(
            "SELECT * FROM notification_channels WHERE tenant_id = ? AND id = ?", (tenant_id, channel_id)
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        return self._row_to_channel(row)

    async def delete_channel(
        self, db: Any, tenant_id: str, channel_id: str
    ) -> bool:
        async with db.execute(
            "DELETE FROM notification_channels WHERE tenant_id = ? AND id = ?", (tenant_id, channel_id)
        ) as cur:
            deleted = cur.rowcount > 0
        await db.commit()
        return deleted

    def _row_to_channel(self, r: Any) -> NotificationChannel:
        return NotificationChannel(
            id=r["id"],
            channel_type=r["channel_type"],
            enabled=bool(r["enabled"]),
            config=json.loads(r["config"]),
            last_test_status=r["last_test_status"],
            last_test_at=r["last_test_at"],
            created_at=r["created_at"],
        )

    # ------------------------------------------------------------------
    # Notification history
    # ------------------------------------------------------------------

    async def save_notification(
        self, db: Any, tenant_id: str, record: NotificationRecord
    ) -> None:
        await db.execute(
            """INSERT INTO notification_history
                 (id, tenant_id, channel_type, recipient, subject, body, status, created_at,
                  event_type, severity, link, note)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                record.id,
                tenant_id,
                record.channel_type,
                record.recipient,
                record.subject,
                record.body,
                record.status,
                record.created_at,
                record.event_type,
                record.severity,
                record.link,
                record.note,
            ),
        )
        await db.commit()

    async def list_notifications(
        self,
        db: Any,
        tenant_id: str,
        *,
        limit: int | None = 50,
        offset: int = 0,
        channel_type: str | None = None,
        status: str | None = None,
        sort_by: str | None = None,
        sort_order: str = "desc",
    ) -> list[NotificationRecord]:
        where_parts: list[str] = ["tenant_id = ?"]
        params: list[object] = [tenant_id]
        if channel_type:
            where_parts.append("channel_type = ?")
            params.append(channel_type)
        if status:
            where_parts.append("status = ?")
            params.append(status)
        where_clause = "WHERE " + " AND ".join(where_parts)
        order = _order_clause(
            _HISTORY_SORT_COLUMNS, sort_by, sort_order, "created_at DESC"
        )
        sql = f"SELECT * FROM notification_history {where_clause} {order}"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])
        async with db.execute(sql, params) as cur:
            rows = await cur.fetchall()
        return [self._row_to_notification(r) for r in rows]

    async def count_notifications(
        self,
        db: Any,
        tenant_id: str,
        *,
        channel_type: str | None = None,
        status: str | None = None,
    ) -> int:
        where_parts: list[str] = ["tenant_id = ?"]
        params: list[object] = [tenant_id]
        if channel_type:
            where_parts.append("channel_type = ?")
            params.append(channel_type)
        if status:
            where_parts.append("status = ?")
            params.append(status)
        where_clause = "WHERE " + " AND ".join(where_parts)
        sql = f"SELECT COUNT(*) FROM notification_history {where_clause}"
        async with db.execute(sql, params) as cur:
            row = await cur.fetchone()
        return row[0] if row else 0

    def _row_to_notification(self, r: Any) -> NotificationRecord:
        return NotificationRecord(
            id=r["id"],
            channel_type=r["channel_type"],
            recipient=r["recipient"],
            subject=r["subject"],
            body=r["body"],
            status=r["status"],
            created_at=r["created_at"],
            event_type=r["event_type"],
            severity=r["severity"],
            link=r["link"],
            note=r["note"],
        )

    # -- In-app inbox (the bell) -------------------------------------------------------
    #
    #   notification_history (channel_type 'in_app')  ◀── LEFT JOIN ──  notification_reads
    #   one row per notification                                         (tenant, user, notification)

    async def list_inbox(
        self, db: Any, tenant_id: str, user_id: str, *,
        unread_only: bool = False, limit: int = 50, offset: int = 0,
    ) -> list[tuple[NotificationRecord, bool]]:
        sql = """
            SELECT h.*, (r.notification_id IS NOT NULL) AS is_read
            FROM notification_history h
            LEFT JOIN notification_reads r
              ON r.tenant_id = h.tenant_id AND r.user_id = ? AND r.notification_id = h.id
            WHERE h.tenant_id = ? AND h.channel_type = 'in_app'
        """
        params: list[object] = [user_id, tenant_id]
        if unread_only:
            sql += " AND r.notification_id IS NULL"
        sql += " ORDER BY h.created_at DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        async with db.execute(sql, params) as cur:
            rows = await cur.fetchall()
        return [(self._row_to_notification(r), bool(r["is_read"])) for r in rows]

    async def count_unread_inbox(self, db: Any, tenant_id: str, user_id: str) -> int:
        async with db.execute(
            """SELECT COUNT(*) FROM notification_history h
               WHERE h.tenant_id = ? AND h.channel_type = 'in_app'
                 AND NOT EXISTS (
                   SELECT 1 FROM notification_reads r
                   WHERE r.tenant_id = h.tenant_id AND r.user_id = ? AND r.notification_id = h.id)""",
            (tenant_id, user_id),
        ) as cur:
            row = await cur.fetchone()
        return int(row[0]) if row else 0

    async def mark_inbox_read(self, db: Any, tenant_id: str, user_id: str, notification_id: str) -> bool:
        async with db.execute(
            """INSERT INTO notification_reads (tenant_id, user_id, notification_id)
               SELECT h.tenant_id, ?, h.id FROM notification_history h
               WHERE h.tenant_id = ? AND h.id = ? AND h.channel_type = 'in_app'
               ON CONFLICT DO NOTHING
               RETURNING notification_id""",
            (user_id, tenant_id, notification_id),
        ) as cur:
            inserted = await cur.fetchone()
        await db.commit()
        if inserted:
            return True
        # Already read, or no such notification in this tenant's inbox.
        async with db.execute(
            "SELECT 1 FROM notification_history WHERE tenant_id = ? AND id = ? AND channel_type = 'in_app'",
            (tenant_id, notification_id),
        ) as cur:
            return await cur.fetchone() is not None

    async def mark_all_inbox_read(self, db: Any, tenant_id: str, user_id: str) -> int:
        async with db.execute(
            """INSERT INTO notification_reads (tenant_id, user_id, notification_id)
               SELECT h.tenant_id, ?, h.id FROM notification_history h
               WHERE h.tenant_id = ? AND h.channel_type = 'in_app'
               ON CONFLICT DO NOTHING
               RETURNING notification_id""",
            (user_id, tenant_id),
        ) as cur:
            rows = await cur.fetchall()
        await db.commit()
        return len(rows)
