"""Alert rule CRUD repository."""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from agenttel_server.platform.storage.tenant_rows import refuse_another_tenants_row

logger = logging.getLogger(__name__)


def _float_or_none(value: object) -> float | None:
    """A clear threshold as stored: a float, or None for clearing at the threshold itself."""
    return None if value is None else float(value)


class AlertRuleRepository:
    """Persistent storage for alert rules."""

    async def save_alert_rule(self, db, tenant_id: str, rule: dict) -> None:
        """Insert or update the tenant's alert rule. An id another tenant's rule has writes
        nothing and raises AnotherTenantsRowError."""
        now = datetime.now(timezone.utc).isoformat()
        async with db.execute(
            """INSERT INTO alert_rules
                 (id, tenant_id, service_name, operation_name, metric_name,
                  condition, threshold, window_minutes, severity, enabled,
                  silenced_at, silence_reason, created_by, created_at, updated_at,
                  silenced_until, for_minutes, clear_threshold)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                 threshold = excluded.threshold,
                 condition = excluded.condition,
                 window_minutes = excluded.window_minutes,
                 severity = excluded.severity,
                 enabled = excluded.enabled,
                 silenced_at = excluded.silenced_at,
                 silence_reason = excluded.silence_reason,
                 updated_at = excluded.updated_at,
                 silenced_until = excluded.silenced_until,
                 for_minutes = excluded.for_minutes,
                 clear_threshold = excluded.clear_threshold
               WHERE alert_rules.tenant_id = excluded.tenant_id""",
            (
                rule["id"],
                tenant_id,
                rule["service_name"],
                rule["operation_name"],
                rule["metric_name"],
                rule.get("condition", "gt"),
                float(rule["threshold"]),
                int(rule.get("window_minutes", 5)),
                rule.get("severity", "medium"),
                1 if rule.get("enabled", True) else 0,
                rule.get("silenced_at"),
                rule.get("silence_reason"),
                rule.get("created_by", "agent"),
                rule.get("created_at", now),
                now,
                rule.get("silenced_until"),
                int(rule.get("for_minutes") or 0),
                _float_or_none(rule.get("clear_threshold")),
            ),
        ) as cur:
            written = cur.rowcount
        await db.commit()
        await refuse_another_tenants_row(db, written, "alert_rules", rule["id"], tenant_id)

    async def get_alert_rule(self, db, tenant_id: str, rule_id: str) -> dict | None:
        """Get a single alert rule by ID."""
        async with db.execute(
            "SELECT * FROM alert_rules WHERE tenant_id = ? AND id = ?",
            (tenant_id, rule_id),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        return self._row_to_dict(row)

    async def list_alert_rules(
        self,
        db,
        tenant_id: str,
        *,
        service_name: str | None = None,
        enabled: bool | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[dict]:
        """List alert rules with optional filters."""
        where = ["tenant_id = ?"]
        params: list[object] = [tenant_id]
        if service_name is not None:
            where.append("service_name = ?")
            params.append(service_name)
        if enabled is not None:
            where.append("enabled = ?")
            params.append(1 if enabled else 0)

        sql = f"SELECT * FROM alert_rules WHERE {' AND '.join(where)} ORDER BY updated_at DESC"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])

        async with db.execute(sql, params) as cur:
            rows = await cur.fetchall()
        return [self._row_to_dict(r) for r in rows]

    async def delete_alert_rule(self, db, tenant_id: str, rule_id: str) -> bool:
        """Delete an alert rule. Returns True if deleted."""
        async with db.execute(
            "DELETE FROM alert_rules WHERE tenant_id = ? AND id = ?",
            (tenant_id, rule_id),
        ) as cur:
            deleted = cur.rowcount > 0
        await db.commit()
        return deleted

    async def get_rules_for_service_op(
        self, db, tenant_id: str, service_name: str, operation_name: str,
    ) -> list[dict]:
        """Get all rules for a specific service/operation pair."""
        async with db.execute(
            "SELECT * FROM alert_rules WHERE tenant_id = ? AND service_name = ? AND operation_name = ?",
            (tenant_id, service_name, operation_name),
        ) as cur:
            rows = await cur.fetchall()
        return [self._row_to_dict(r) for r in rows]

    async def update_alert_rule(
        self, db, tenant_id: str, rule_id: str, updates: dict,
    ) -> bool:
        """Partial update of an alert rule. Returns True if updated."""
        allowed = {
            "threshold", "condition", "window_minutes", "severity", "enabled", "silenced_at", "silence_reason",
            "silenced_until", "for_minutes", "clear_threshold",
        }
        sets = []
        params: list[object] = []
        for key, val in updates.items():
            if key in allowed:
                if key == "enabled":
                    val = 1 if val else 0
                elif key == "for_minutes":
                    val = int(val or 0)
                elif key == "clear_threshold":
                    val = _float_or_none(val)
                sets.append(f"{key} = ?")
                params.append(val)
        if not sets:
            return False
        sets.append("updated_at = ?")
        params.append(datetime.now(timezone.utc).isoformat())
        params.extend([tenant_id, rule_id])
        sql = f"UPDATE alert_rules SET {', '.join(sets)} WHERE tenant_id = ? AND id = ?"
        async with db.execute(sql, params) as cur:
            updated = cur.rowcount > 0
        await db.commit()
        return updated

    @staticmethod
    def _row_to_dict(row) -> dict:
        d = dict(row)
        d["enabled"] = bool(d.get("enabled", 0))
        return d
