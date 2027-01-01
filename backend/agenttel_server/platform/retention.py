"""Data retention: how long the platform keeps what it stores."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone

from pydantic import BaseModel, ConfigDict

from agenttel_server.config import settings
from agenttel_server.models.telemetry_store import RetentionSettings, kept_from
from agenttel_server.platform import prometheus

logger = logging.getLogger(__name__)


class ControlPlaneRetention(BaseModel):
    """Days each control-plane table keeps its rows. 0 or less keeps them forever, as for telemetry."""

    model_config = ConfigDict(frozen=True)

    health_scores_days: int
    notification_history_days: int
    audit_entries_days: int
    alert_history_days: int


# A plugin's limits for one tenant: given the tenant id and the install's settings,
# what to keep for that tenant (PluginContext.set_tenant_retention).
TenantRetention = Callable[[str, ControlPlaneRetention], Awaitable[ControlPlaneRetention]]


# Control-plane tables whose retention column is a TIMESTAMPTZ, not ISO text.
_TIMESTAMPTZ_TABLES = frozenset({"alert_history"})

# The first pass runs this long after start, then every interval: a stack
# restarted daily used to never reach its first pass.
FIRST_PASS_DELAY_SEC = 300


class RetentionPassError(RuntimeError):
    """Steps of a retention pass that failed, each named; every other step was tried."""

    def __init__(self, failed: list[str]) -> None:
        self.failed = failed
        super().__init__("retention steps failed: " + ", ".join(failed))


class RetentionPolicy:
    """Manages automatic data cleanup based on retention windows.

        each pass ──▶ control-plane tables per tenant (DELETE by age): the install's
                  │   settings, unless a plugin sets a tenant's limits
                  └─▶ telemetry_store.apply_retention() once (spans, logs, points):
                      the install's settings, always

    A setting of 0 or less keeps what it covers forever, in both. Each step runs whatever another
    did, and the pass counts as run (agenttel_background_pass_last_success_timestamp_seconds,
    name "retention") only when every one succeeded.
    """

    def __init__(self) -> None:
        self._tenant_retention: TenantRetention | None = None

    def set_tenant_retention(self, resolver: TenantRetention | None) -> None:
        """Use a plugin's limits per tenant; None goes back to the install's settings."""
        self._tenant_retention = resolver

    async def limits(self, tenant_id: str | None = None) -> ControlPlaneRetention:
        """What the control-plane tables keep: the install's settings, or a plugin's limits for this
        tenant if one set them."""
        limits = ControlPlaneRetention(
            health_scores_days=self.health_scores_days,
            notification_history_days=self.notification_history_days,
            audit_entries_days=self.audit_entries_days,
            alert_history_days=self.alert_history_days,
        )
        if tenant_id is not None and self._tenant_retention is not None:
            limits = await self._tenant_retention(tenant_id, limits)
        return limits

    async def audit_kept_from(self, tenant_id: str, now: datetime) -> datetime | None:
        """The oldest audit entry time this tenant keeps as of ``now``: a pass can have deleted any entry
        before it. None while it keeps them forever. So a drill-down into an old bucket can say its
        "What the agents did" is empty because the log no longer reaches it, not because they did nothing."""
        days = (await self.limits(tenant_id)).audit_entries_days
        return kept_from(days, now)

    @property
    def metrics_timeseries_days(self) -> int:
        return settings.retention_raw_days

    @property
    def health_scores_days(self) -> int:
        return settings.retention_rollup_days

    @property
    def audit_entries_days(self) -> int:
        return settings.retention_audit_days

    @property
    def alert_history_days(self) -> int:
        return settings.retention_alert_history_days

    @property
    def incident_events_days(self) -> int:
        return 180

    @property
    def notification_history_days(self) -> int:
        return settings.retention_event_days

    @property
    def telemetry_events_days(self) -> int:
        return settings.retention_event_days

    async def cleanup(self, db, tenant_id: str | None = None) -> dict[str, int]:
        """Run DELETE-based cleanup for expired data.

        Parameters
        ----------
        db:
            Database connection.
        tenant_id:
            If provided, only delete rows belonging to this tenant.
            If None, delete across all tenants.

        How long rows stay comes from the install's settings, or from a plugin's
        limits for this tenant if one set them. Returns counts of deleted rows. Every
        table is tried; then RetentionPassError names the ones that failed.
        """
        now = datetime.now(timezone.utc)
        results: dict[str, int] = {}

        limits = await self.limits(tenant_id)

        # Control-plane tables only: telemetry (spans, logs, metric points)
        # expires through the telemetry store (apply_retention in run_pass).
        cleanup_rules = [
            ("health_scores", "computed_at", limits.health_scores_days),
            ("audit_entries", "timestamp", limits.audit_entries_days),
            ("notification_history", "created_at", limits.notification_history_days),
            ("alert_history", "changed_at", limits.alert_history_days),
        ]

        failed: list[str] = []
        for table, column, days in cleanup_rules:
            kept = kept_from(days, now)
            if kept is None:  # kept forever
                results[table] = 0
                continue
            try:
                # The TEXT time columns take ISO text; asyncpg takes only a datetime for a TIMESTAMPTZ one.
                cutoff = kept if table in _TIMESTAMPTZ_TABLES else kept.isoformat()
                if tenant_id is not None:
                    cursor = await db.execute(
                        f"DELETE FROM {table} WHERE {column} < ? AND tenant_id = ?",
                        (cutoff, tenant_id),
                    )
                else:
                    cursor = await db.execute(
                        f"DELETE FROM {table} WHERE {column} < ?", (cutoff,)
                    )
                results[table] = cursor.rowcount
            except Exception as exc:
                logger.warning("Retention cleanup failed for %s: %s", table, exc)
                results[table] = 0
                failed.append(table)

        # Read markers for the notifications just deleted (notification_reads, per user)
        try:
            if tenant_id is not None:
                cursor = await db.execute(
                    """DELETE FROM notification_reads r WHERE r.tenant_id = ?
                       AND NOT EXISTS (SELECT 1 FROM notification_history h
                                       WHERE h.tenant_id = r.tenant_id AND h.id = r.notification_id)""",
                    (tenant_id,),
                )
            else:
                cursor = await db.execute(
                    """DELETE FROM notification_reads r WHERE NOT EXISTS
                       (SELECT 1 FROM notification_history h
                        WHERE h.tenant_id = r.tenant_id AND h.id = r.notification_id)""",
                )
            results["notification_reads"] = cursor.rowcount
        except Exception as exc:
            logger.warning("Retention cleanup failed for notification_reads: %s", exc)
            results["notification_reads"] = 0
            failed.append("notification_reads")

        await db.commit()

        total = sum(results.values())
        if total > 0:
            scope = f"tenant={tenant_id}" if tenant_id else "global"
            logger.info(
                "Retention cleanup (%s): deleted %d rows across %d tables",
                scope,
                total,
                len([v for v in results.values() if v > 0]),
            )
        if failed:
            raise RetentionPassError(failed)
        return results

    async def run_pass(self, db) -> None:
        """One retention pass: control-plane tables per tenant, then telemetry, each whatever the
        other did. Recorded as run only when every step succeeded; a failed one is logged and tried
        again at the next pass. Never raises, as the derive and aggregate passes don't: the next pass
        runs whatever this one met, since nothing else removes the data."""
        try:
            with prometheus.background_pass("retention"):
                failed = await self._run_steps(db)
                if failed:
                    raise RetentionPassError(failed)
        except RetentionPassError as exc:
            logger.error("Retention pass incomplete, tried again next pass: %s", exc)
        except Exception:
            logger.exception("Retention pass failed, tried again next pass")

    async def _run_steps(self, db) -> list[str]:
        """The pass's steps, each tried whatever another did; the ones that failed."""
        from agenttel_server.data.storage import storage
        from agenttel_server.platform.telemetry_store import telemetry_store

        failed: list[str] = []
        try:
            tenants = await storage.list_tenants()
            if tenants:
                for t in tenants:
                    try:
                        await self.cleanup(db, tenant_id=t["id"])
                    except Exception:
                        logger.exception("Retention cleanup failed for tenant %s", t["id"])
                        failed.append(f"control plane for tenant {t['id']}")
            else:
                await self.cleanup(db)
        except Exception:
            logger.exception("Retention cleanup cycle failed")
            failed.append("control plane")
        try:
            await telemetry_store.apply_retention(RetentionSettings(
                raw_days=settings.retention_raw_days,
                log_days=settings.retention_event_days,
                minute_rollup_days=settings.retention_rollup_days,
            ))
        except Exception:
            logger.exception("Telemetry retention failed; will retry next pass")
            failed.append("telemetry")
        return failed

    async def run_periodic(self, db, interval_hours: int) -> None:
        """Background task: a pass 5 minutes after start, then every ``interval_hours``."""
        logger.info("Retention scheduler started (interval=%dh)", interval_hours)
        delay = FIRST_PASS_DELAY_SEC
        try:
            while True:
                await asyncio.sleep(delay)
                await self.run_pass(db)
                delay = interval_hours * 3600
        except asyncio.CancelledError:
            logger.info("Retention scheduler stopped")

    async def get_table_sizes(self, db) -> dict[str, int]:
        """Get row counts for main tables (useful for monitoring)."""
        tables = [
            "metrics_timeseries", "metrics_rollups", "health_scores",
            "audit_entries", "incidents", "incident_events",
            "notification_history", "alert_history", "slos", "services",
            "telemetry_events",
        ]
        sizes: dict[str, int] = {}
        for table in tables:
            try:
                async with db.execute(f"SELECT COUNT(*) FROM {table}") as cur:
                    row = await cur.fetchone()
                    sizes[table] = row[0] if row else 0
            except Exception:
                sizes[table] = -1
        return sizes


retention_policy = RetentionPolicy()
