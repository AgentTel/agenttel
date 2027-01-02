"""SLO, SLO Budget, and SLO Proposal CRUD repository."""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from agenttel_server.models.explanation import WordedBy
from agenttel_server.models.service import NON_ENTRY_SPAN_KINDS, service_tier
from agenttel_server.models.slo import (
    SLO_REMOVED_REASON,
    ProposalRisk,
    RemovedSlo,
    SloBudget,
    SloDefinition,
    SloProposal,
    SloType,
)
from agenttel_server.platform.slo.status import SEVERITY, STALE_OVER, slo_status
from agenttel_server.platform.storage.repositories.audit import _json_object, _stored_time
from agenttel_server.platform.storage.repositories.services import _escape_like
from agenttel_server.platform.storage.tenant_rows import (
    AnotherTenantsRowError,
    owned_by_another_tenant,
    refuse_another_tenants_row,
)

# Allowed sort columns -- used to prevent SQL injection
_SLO_SORT_COLUMNS = {"id", "name", "service_name", "slo_type", "target", "created_at"}
# Budget columns live in slo_budgets; sorted via the LEFT JOIN with NULLS LAST.
_SLO_BUDGET_SORT_COLUMNS = {"burn_rate", "budget_remaining", "budget_minutes_remaining"}
# The SLO list's default: status severity, then burn rate.
SORT_BY_STATUS = "status"
_PROPOSAL_SORT_COLUMNS = {
    "id", "service_name", "slo_type", "proposed_target", "created_at", "status", "decided_at",
}
# slo_id of an approved proposal the start-up backfill checked and could not link to an
# SLO: later starts skip it, and it reads as None (backfill_proposal_slo_ids).
UNLINKED_SLO_ID = ""


# A removed SLO keeps its row and history, and no read of SLOs returns it: every read below
# goes through _live_slos or names this. A reader of removed rows calls get_removed_slo or
# list_removed_slos, and tests/test_slo_remove.py fails on a read of the table elsewhere.
LIVE = "removed_at IS NULL"


def _live_slos(
    tenant_id: str,
    *,
    alias: str = "",
    service_name: str | None = None,
    slo_type: str | None = None,
    search: str | None = None,
    removed_after: datetime | None = None,
) -> tuple[str, list[object]]:
    """The WHERE clause of a read that lists SLOs, and its params: the tenant's, not removed,
    unless the read asks for those removed after a time as well."""
    column = f"{alias}." if alias else ""
    parts: list[str] = [f"{column}tenant_id = ?"]
    params: list[object] = [tenant_id]
    if removed_after is None:
        parts.append(f"{column}{LIVE}")
    else:
        parts.append(f"({column}{LIVE} OR {column}removed_at > ?)")
        params.append(removed_after)
    if service_name:
        parts.append(f"{column}service_name = ?")
        params.append(service_name)
    if slo_type:
        parts.append(f"{column}slo_type = ?")
        params.append(slo_type)
    if search:
        parts.append(f"(LOWER({column}name) LIKE ? ESCAPE '\\' OR LOWER({column}service_name) LIKE ? ESCAPE '\\')")
        pattern = f"%{_escape_like(search.lower())}%"
        params.extend([pattern, pattern])
    return "WHERE " + " AND ".join(parts), params


def _dt(value: Any) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _budget(row: Any) -> SloBudget:
    """An ``slo_budgets`` row as an SloBudget."""
    return SloBudget(
        slo_id=row["slo_id"],
        budget_remaining=row["budget_remaining"],
        burn_rate=row["burn_rate"],
        budget_minutes_remaining=row["budget_minutes_remaining"],
        computed_at=datetime.fromisoformat(row["computed_at"]),
        has_data=row["has_data"],
        covered_from=_dt(row["covered_from"]),
        warming_up=bool(row["warming_up"]),
        warming_up_until=_dt(row["warming_up_until"]),
        status=row["status"],
        status_reason=row["status_reason"],
        status_since=_dt(row["status_since"]),
        firing_alert=json.loads(row["firing_alert"]) if row["firing_alert"] else None,
        burn_windows=json.loads(row["burn_windows"]) if row["burn_windows"] else None,
        sli=row["sli"],
        p99_ms=row["p99_ms"],
        exhaustion_hours=row["exhaustion_hours"],
        bad=row["bad"],
        total=row["total"],
        allowed_bad=row["allowed_bad"],
        low_traffic=bool(row["low_traffic"]),
        stale_since=_dt(row["stale_since"]),
        sli_set=row["sli_set"],
        entry_lookback_days=row["entry_lookback_days"],
        served_none_last_hour=bool(row["served_none_last_hour"]),
        at_risk_line=row["at_risk_line"],
        alert_cleared_at=_dt(row["alert_cleared_at"]),
    )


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


class SloRepository:
    """SLO, Budget, Proposal and Coverage CRUD operations."""

    # ------------------------------------------------------------------
    # SLOs
    # ------------------------------------------------------------------

    async def save_slo(self, db: Any, tenant_id: str, slo: SloDefinition) -> None:
        # `updated_at` is DB-driven (NOW()) on both INSERT and UPDATE so the
        # value is always single-sourced from the database clock — no app/DB
        # clock skew. `created_at` is preserved across UPDATE. A removed SLO's save writes nothing; an id
        # another tenant's SLO has writes nothing and raises AnotherTenantsRowError.
        async with db.execute(
            """INSERT INTO slos
                 (id, tenant_id, name, service_name, operation_name, slo_type, target,
                  window_days, latency_objective, created_at, updated_at, created_by)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NOW(), ?)
               ON CONFLICT(id) DO UPDATE SET
                 name=excluded.name, target=excluded.target,
                 window_days=excluded.window_days,
                 latency_objective=excluded.latency_objective,
                 updated_at=NOW()
               WHERE slos.tenant_id = excluded.tenant_id AND slos.removed_at IS NULL""",
            (
                slo.id,
                tenant_id,
                slo.name,
                slo.service_name,
                slo.operation_name,
                slo.slo_type.value,
                slo.target,
                slo.window_days,
                slo.latency_objective,
                slo.created_at,
                slo.created_by,
            ),
        ) as cur:
            written = cur.rowcount
        await db.commit()
        await refuse_another_tenants_row(db, written, "slos", slo.id, tenant_id)

    async def get_slo(
        self, db: Any, tenant_id: str, slo_id: str
    ) -> SloDefinition | None:
        async with db.execute(
            f"SELECT * FROM slos WHERE tenant_id = ? AND id = ? AND {LIVE}", (tenant_id, slo_id),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        return self._row_to_slo(row)

    async def get_removed_slo(self, db: Any, tenant_id: str, slo_id: str) -> RemovedSlo | None:
        """The SLO if it was removed: for saying so, never for measuring or listing it."""
        async with db.execute(
            "SELECT * FROM slos WHERE tenant_id = ? AND id = ? AND removed_at IS NOT NULL", (tenant_id, slo_id),
        ) as cur:
            row = await cur.fetchone()
        return None if row is None else self._row_to_removed(row)

    async def list_removed_slos(self, db: Any, tenant_id: str) -> list[RemovedSlo]:
        """The tenant's removed SLOs, newest removal first: what the SLO agent doesn't propose
        again, and the freezes that stay until a person lifts them."""
        async with db.execute(
            "SELECT * FROM slos WHERE tenant_id = ? AND removed_at IS NOT NULL ORDER BY removed_at DESC", (tenant_id,),
        ) as cur:
            rows = await cur.fetchall()
        return [self._row_to_removed(r) for r in rows]

    async def mark_slo_removed(self, db: Any, tenant_id: str, slo_id: str, removed_by: str) -> RemovedSlo | None:
        """Mark the SLO removed, only if it isn't yet: None if there's nothing to remove.
        Run in the removal's transaction. removed_at is the database clock, as updated_at is."""
        async with db.execute(
            f"""UPDATE slos SET removed_at = NOW(), removed_by = ?, updated_at = NOW()
                WHERE tenant_id = ? AND id = ? AND {LIVE}
                RETURNING *""",
            (removed_by, tenant_id, slo_id),
        ) as cur:
            row = await cur.fetchone()
        return None if row is None else self._row_to_removed(row)

    async def expire_waiting_proposals(self, db: Any, tenant_id: str, slo: RemovedSlo) -> list[str]:
        """End the pending and snoozed proposals for what was removed (same service, operation
        and type), which would otherwise wait or come back from a snooze. Returns their ids.
        Run in the removal's transaction."""
        async with db.execute(
            """UPDATE slo_proposals SET
                 status = 'expired', closed_reason = ?, snoozed_until = NULL,
                 decided_by = ?, decided_at = NOW(), updated_at = NOW()
               WHERE tenant_id = ? AND status IN ('pending', 'snoozed')
                 AND service_name = ? AND COALESCE(operation_name, '') = ? AND slo_type = ?
               RETURNING id""",
            (
                SLO_REMOVED_REASON, slo.removed_by, tenant_id,
                slo.service_name, slo.operation_name or "", slo.slo_type.value,
            ),
        ) as cur:
            return [r["id"] for r in await cur.fetchall()]

    _UPDATABLE_FIELDS = ("name", "target", "window_days", "slo_type", "latency_objective")

    async def update_slo(
        self, db: Any, tenant_id: str, slo_id: str, fields: dict[str, Any]
    ) -> SloDefinition | None:
        """Partial UPDATE of an SLO. Returns the updated row, or None if not found.

        Only `name`, `target`, `window_days`, `slo_type`, `latency_objective` may be updated.
        `updated_at` is set to NOW() by the database; `created_at` and
        `created_by` are immutable through this path.
        """
        updates: dict[str, Any] = {}
        for col in self._UPDATABLE_FIELDS:
            if col not in fields:
                continue
            value = fields[col]
            if col == "slo_type" and hasattr(value, "value"):
                value = value.value
            updates[col] = value

        if not updates:
            return await self.get_slo(db, tenant_id, slo_id)

        set_clause = ", ".join(f"{col} = ?" for col in updates) + ", updated_at = NOW()"
        params: list[object] = list(updates.values())
        params.extend([tenant_id, slo_id])
        sql = f"UPDATE slos SET {set_clause} WHERE tenant_id = ? AND id = ? AND {LIVE} RETURNING *"
        async with db.execute(sql, params) as cur:
            row = await cur.fetchone()
        await db.commit()
        if row is None:
            return None
        return self._row_to_slo(row)

    async def list_slos(
        self,
        db: Any,
        tenant_id: str,
        service_name: str | None = None,
        *,
        slo_type: str | None = None,
        limit: int | None = None,
        offset: int = 0,
        sort_by: str | None = None,
        sort_order: str = "desc",
        removed_after: datetime | None = None,
    ) -> list[SloDefinition]:
        """The tenant's SLOs. ``removed_after``: also those removed after that time, as RemovedSlo,
        for what looks at the past (the Report). Nothing else asks: they aren't measured or listed."""
        where_clause, params = _live_slos(
            tenant_id, service_name=service_name, slo_type=slo_type, removed_after=removed_after,
        )
        order = _order_clause(_SLO_SORT_COLUMNS, sort_by, sort_order, "created_at ASC")
        sql = f"SELECT * FROM slos {where_clause} {order}"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])
        async with db.execute(sql, params) as cur:
            rows = await cur.fetchall()
        return [self._row_to_removed(r) if r["removed_at"] else self._row_to_slo(r) for r in rows]

    async def count_slos(
        self,
        db: Any,
        tenant_id: str,
        *,
        service_name: str | None = None,
        slo_type: str | None = None,
        search: str | None = None,
    ) -> int:
        where_clause, params = _live_slos(tenant_id, service_name=service_name, slo_type=slo_type, search=search)
        sql = f"SELECT COUNT(*) FROM slos {where_clause}"
        async with db.execute(sql, params) as cur:
            row = await cur.fetchone()
        return row[0] if row else 0

    async def count_slos_by_burn_status(
        self,
        db: Any,
        tenant_id: str,
        *,
        service_name: str | None = None,
        slo_type: str | None = None,
        search: str | None = None,
    ) -> dict[str, int]:
        """Aggregate counts of SLOs by burn-rate health, for the filtered set.

        Returns {'burning': N, 'healthy': M, 'no_data': K} so the UI can show
        global stats independent of the current page. The same filters as
        count_slos / list_slos_with_budgets apply, so meta.total ==
        burning + healthy + no_data.
        """
        where_clause, params = _live_slos(
            tenant_id, alias="s", service_name=service_name, slo_type=slo_type, search=search,
        )
        sql = f"""
            SELECT
              COUNT(*) FILTER (WHERE b.has_data AND b.burn_rate > 1.0) AS burning,
              COUNT(*) FILTER (WHERE b.status = 'healthy') AS healthy,
              COUNT(*) FILTER (WHERE b.status = 'at_risk') AS at_risk,
              COUNT(*) FILTER (WHERE b.status = 'breached') AS breached,
              COUNT(*) FILTER (WHERE b.status = 'warming_up') AS warming_up,
              COUNT(*) FILTER (WHERE b.status = 'stale') AS stale,
              COUNT(*) FILTER (WHERE b.slo_id IS NULL OR b.status = 'no_data') AS no_data
            FROM slos s
            LEFT JOIN slo_budgets b ON b.slo_id = s.id
            {where_clause}
        """
        async with db.execute(sql, params) as cur:
            row = await cur.fetchone()
        keys = ("burning", "healthy", "at_risk", "breached", "warming_up", "stale", "no_data")
        return {key: int((row[key] if row else 0) or 0) for key in keys}

    async def list_slos_with_budgets(
        self,
        db: Any,
        tenant_id: str,
        *,
        service_name: str | None = None,
        slo_type: str | None = None,
        search: str | None = None,
        limit: int | None = None,
        offset: int = 0,
        sort_by: str | None = None,
        sort_order: str = "desc",
    ) -> list[dict]:
        """Return SLOs with their current budget data via LEFT JOIN slo_budgets.

        Single query — replaces N+1 pattern of list_slos + per-SLO get_slo_budget.
        An SLO with no budget yet, or whose window had no requests or too few to measure, has null
        budget columns and ``budget_has_data`` False ("No data"); it
        sorts after measured SLOs whichever way the budget column is sorted.

        Filters: service_name, slo_type, search (matches name OR service_name).
        Sort: SLO columns (s.*) or budget columns (b.*) with NULLS LAST for budgets.
        """
        where_clause, params = _live_slos(
            tenant_id, alias="s", service_name=service_name, slo_type=slo_type, search=search,
        )

        direction = "ASC" if sort_order.lower() == "asc" else "DESC"
        if sort_by == SORT_BY_STATUS:
            # Worst status first, then the hottest: a breached SLO in a quiet hour has no
            # burn rate, and stays above every healthy one.
            ranks = " ".join(f"WHEN '{status}' THEN {rank}" for rank, status in enumerate(SEVERITY))
            order = (
                f"ORDER BY CASE WHEN b.slo_id IS NULL OR NOT b.has_data THEN {len(SEVERITY)} "
                f"ELSE CASE b.status {ranks} ELSE {len(SEVERITY)} END END, "
                "CASE WHEN b.has_data THEN b.burn_rate END DESC NULLS LAST, s.created_at DESC"
            )
        elif sort_by and sort_by in _SLO_BUDGET_SORT_COLUMNS:
            order = (
                f"ORDER BY CASE WHEN b.has_data THEN b.{sort_by} END {direction} NULLS LAST, "
                "s.created_at DESC"
            )
        elif sort_by and sort_by in _SLO_SORT_COLUMNS:
            order = f"ORDER BY s.{sort_by} {direction}, s.created_at DESC"
        else:
            order = "ORDER BY s.created_at ASC"

        sql = f"""
            SELECT s.id, s.name, s.service_name, s.operation_name, s.slo_type,
                   s.target, s.window_days, s.latency_objective, s.created_at, s.updated_at, s.created_by,
                   CASE WHEN b.has_data THEN b.burn_rate END AS burn_rate,
                   CASE WHEN b.has_data THEN b.budget_remaining END AS budget_remaining,
                   CASE WHEN b.has_data THEN b.budget_minutes_remaining END AS budget_minutes_remaining,
                   b.computed_at AS budget_computed_at,
                   COALESCE(b.has_data, FALSE) AS budget_has_data,
                   CASE WHEN b.has_data THEN b.covered_from END AS budget_covered_from,
                   COALESCE(b.has_data AND b.warming_up, FALSE) AS budget_warming_up,
                   CASE WHEN b.has_data AND b.warming_up THEN b.warming_up_until END AS budget_warming_up_until,
                   CASE WHEN b.slo_id IS NULL THEN 'no_data' ELSE b.status END AS budget_status,
                   CASE WHEN b.slo_id IS NULL THEN 'no_requests' ELSE b.status_reason END AS budget_status_reason,
                   b.status_since AS budget_status_since,
                   b.stale_since AS budget_stale_since,
                   CASE WHEN b.has_data THEN b.sli END AS budget_sli,
                   CASE WHEN b.has_data THEN b.exhaustion_hours END AS budget_exhaustion_hours,
                   CASE WHEN b.has_data THEN b.bad END AS budget_bad,
                   CASE WHEN b.has_data THEN b.total END AS budget_total,
                   CASE WHEN b.has_data THEN b.allowed_bad END AS budget_allowed_bad,
                   COALESCE(b.has_data AND b.low_traffic, FALSE) AS budget_low_traffic,
                   EXISTS (
                     SELECT 1 FROM deploy_freezes f
                     WHERE f.tenant_id = s.tenant_id AND f.service_name = s.service_name AND f.lifted_at IS NULL
                   ) AS service_frozen
            FROM slos s
            LEFT JOIN slo_budgets b ON b.slo_id = s.id
            {where_clause}
            {order}
        """
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])

        async with db.execute(sql, params) as cur:
            rows = await cur.fetchall()
        return [
            {
                **self._row_to_definition(r),
                "id": r["id"],
                "name": r["name"],
                "service_name": r["service_name"],
                "operation_name": r["operation_name"],
                "slo_type": r["slo_type"],
                "target": r["target"],
                "window_days": r["window_days"],
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
                "created_by": r["created_by"],
                "burn_rate": r["burn_rate"],
                "budget_remaining": r["budget_remaining"],
                "budget_minutes_remaining": r["budget_minutes_remaining"],
                "budget_computed_at": r["budget_computed_at"],
                "budget_has_data": r["budget_has_data"],
                "budget_covered_from": r["budget_covered_from"],
                "budget_warming_up": r["budget_warming_up"],
                "budget_warming_up_until": r["budget_warming_up_until"],
                "budget_status": r["budget_status"],
                "budget_status_reason": r["budget_status_reason"],
                "budget_status_since": r["budget_status_since"],
                "budget_stale_since": r["budget_stale_since"],
                "budget_sli": r["budget_sli"],
                "budget_exhaustion_hours": r["budget_exhaustion_hours"],
                "budget_bad": r["budget_bad"],
                "budget_total": r["budget_total"],
                "budget_allowed_bad": r["budget_allowed_bad"],
                "budget_low_traffic": r["budget_low_traffic"],
                "service_frozen": r["service_frozen"],
            }
            for r in rows
        ]

    def _row_to_definition(self, r: Any) -> dict[str, Any]:
        """What a list row can't select: the fields SloDefinition computes from what it stores."""
        slo = self._row_to_slo(r)
        return {
            "objective": slo.objective,
            "threshold_ms": slo.threshold_ms,
            "statement": slo.statement,
            "statement_short": slo.statement_short,
            "unmeasurable_reason": slo.unmeasurable_reason,
            "bad_noun": slo.bad_noun,
        }

    def _row_to_slo(self, r: Any) -> SloDefinition:
        # asyncpg returns TIMESTAMPTZ as timezone-aware datetime directly —
        # no fromisoformat() needed after the 009 migration.
        return SloDefinition(
            id=r["id"],
            name=r["name"],
            service_name=r["service_name"],
            operation_name=r["operation_name"],
            slo_type=SloType(r["slo_type"]),
            target=r["target"],
            window_days=r["window_days"],
            latency_objective=r["latency_objective"],
            created_at=r["created_at"],
            updated_at=r.get("updated_at"),
            created_by=r["created_by"],
        )

    def _row_to_removed(self, r: Any) -> RemovedSlo:
        return RemovedSlo(
            **self._row_to_slo(r).model_dump(),
            removed_at=r["removed_at"],
            removed_by=r["removed_by"] or "",
        )

    # ------------------------------------------------------------------
    # SLO Budgets (no tenant_id — references slos table)
    # ------------------------------------------------------------------

    async def save_slo_budget(
        self, db: Any, tenant_id: str, budget: SloBudget
    ) -> None:
        """Upsert a budget. While its status holds, the saved status_since is kept.
        alert_cleared_at is this measurement's time when the saved row had an alert firing and this budget
        has none, nothing while one fires, else the saved one.

        A budget saved without a status (measured elsewhere) gets ``slo_status`` of it.

        slo_budgets has no tenant of its own: a budget is its SLO's. One for another tenant's SLO writes
        nothing and raises AnotherTenantsRowError. An SLO's tenant never changes, so it is read first.
        """
        if await owned_by_another_tenant(db, "slos", budget.slo_id, tenant_id):
            raise AnotherTenantsRowError("slo_budgets", budget.slo_id)
        status = budget.status or slo_status(budget)
        await db.execute(
            """INSERT INTO slo_budgets
                 (slo_id, budget_remaining, burn_rate, budget_minutes_remaining, computed_at, has_data,
                  covered_from, warming_up, warming_up_until, status, status_reason, status_since,
                  firing_alert, burn_windows, sli, p99_ms, exhaustion_hours, bad, total, allowed_bad,
                  low_traffic, stale_since, sli_set, entry_lookback_days, served_none_last_hour, at_risk_line,
                  alert_cleared_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(slo_id) DO UPDATE SET
                 budget_remaining=excluded.budget_remaining,
                 burn_rate=excluded.burn_rate,
                 budget_minutes_remaining=excluded.budget_minutes_remaining,
                 computed_at=excluded.computed_at,
                 has_data=excluded.has_data,
                 covered_from=excluded.covered_from,
                 warming_up=excluded.warming_up,
                 warming_up_until=excluded.warming_up_until,
                 status_since=CASE
                   WHEN slo_budgets.status IS NOT DISTINCT FROM excluded.status
                        AND slo_budgets.status_since IS NOT NULL THEN slo_budgets.status_since
                   ELSE excluded.status_since END,
                 status=excluded.status,
                 status_reason=excluded.status_reason,
                 alert_cleared_at=CASE
                   WHEN excluded.firing_alert IS NOT NULL THEN NULL
                   WHEN slo_budgets.firing_alert IS NOT NULL THEN excluded.computed_at
                   ELSE slo_budgets.alert_cleared_at END,
                 firing_alert=excluded.firing_alert,
                 burn_windows=excluded.burn_windows,
                 sli=excluded.sli,
                 p99_ms=excluded.p99_ms,
                 exhaustion_hours=excluded.exhaustion_hours,
                 bad=excluded.bad,
                 total=excluded.total,
                 allowed_bad=excluded.allowed_bad,
                 low_traffic=excluded.low_traffic,
                 stale_since=excluded.stale_since,
                 sli_set=excluded.sli_set,
                 entry_lookback_days=excluded.entry_lookback_days,
                 served_none_last_hour=excluded.served_none_last_hour,
                 at_risk_line=excluded.at_risk_line
               WHERE NOT EXISTS (
                 SELECT 1 FROM slos s WHERE s.id = slo_budgets.slo_id AND s.removed_at IS NOT NULL
               )""",
            (
                budget.slo_id,
                budget.budget_remaining,
                budget.burn_rate,
                budget.budget_minutes_remaining,
                budget.computed_at.isoformat(),
                budget.has_data,
                budget.covered_from.isoformat() if budget.covered_from else None,
                budget.warming_up,
                budget.warming_up_until.isoformat() if budget.warming_up_until else None,
                status,
                budget.status_reason,
                (budget.status_since or budget.computed_at).isoformat(),
                json.dumps(budget.firing_alert) if budget.firing_alert else None,
                json.dumps([w.model_dump() for w in budget.burn_windows]) if budget.burn_windows else None,
                budget.sli,
                budget.p99_ms,
                budget.exhaustion_hours,
                budget.bad,
                budget.total,
                budget.allowed_bad,
                budget.low_traffic,
                budget.stale_since.isoformat() if budget.stale_since else None,
                budget.sli_set.value if budget.sli_set is not None else None,
                budget.entry_lookback_days,
                budget.served_none_last_hour,
                budget.at_risk_line,
                budget.alert_cleared_at.isoformat() if budget.alert_cleared_at else None,
            ),
        )
        await db.commit()

    async def mark_slo_budgets_stale(
        self, db: Any, tenant_id: str, slo_ids: Sequence[str], at: datetime,
    ) -> None:
        """See ``Storage.mark_slo_budgets_stale``. The figures and computed_at stay as they were."""
        if not slo_ids:
            return
        over = ", ".join(f"'{status}'" for status in STALE_OVER)
        marks = ", ".join("?" for _ in slo_ids)
        when = at.isoformat()
        await db.execute(
            f"""UPDATE slo_budgets SET
                 stale_since = COALESCE(stale_since, ?),
                 status_since = CASE WHEN status IN ({over}) THEN ? ELSE status_since END,
                 status_reason = CASE WHEN status IN ({over}) THEN 'not_measured' ELSE status_reason END,
                 status = CASE WHEN status IN ({over}) THEN 'stale' ELSE status END
               WHERE slo_id IN ({marks})
                 AND slo_id IN (SELECT id FROM slos WHERE tenant_id = ? AND removed_at IS NULL)""",
            (when, when, *slo_ids, tenant_id),
        )
        await db.commit()

    async def get_slo_budget(
        self, db: Any, tenant_id: str, slo_id: str
    ) -> SloBudget | None:
        async with db.execute(
            """SELECT b.* FROM slo_budgets b
               JOIN slos s ON b.slo_id = s.id
               WHERE s.tenant_id = ? AND b.slo_id = ? AND s.removed_at IS NULL""",
            (tenant_id, slo_id),
        ) as cur:
            row = await cur.fetchone()
        return None if row is None else _budget(row)

    async def get_all_slo_budgets(
        self, db: Any, tenant_id: str
    ) -> dict[str, SloBudget]:
        """Fetch ALL SLO budgets for a tenant in a single query.

        Returns a dict keyed by slo_id for O(1) lookups.
        """
        async with db.execute(
            """SELECT b.* FROM slo_budgets b
               JOIN slos s ON b.slo_id = s.id
               WHERE s.tenant_id = ? AND s.removed_at IS NULL""",
            (tenant_id,),
        ) as cur:
            rows = await cur.fetchall()
        return {row["slo_id"]: _budget(row) for row in rows}

    # ------------------------------------------------------------------
    # SLO Proposals
    # ------------------------------------------------------------------

    async def save_slo_proposal(
        self, db: Any, tenant_id: str, proposal: SloProposal
    ) -> None:
        # updated_at bumped on every save (insert OR upsert) — covers the
        # mutation paths (accept/reject/update_proposal) without needing
        # per-endpoint plumbing. Everything the agent's daily re-check refreshes
        # (target, baseline, headroom, data hours, risk...) is carried across too.
        # A save read before a removal doesn't undo the expiry: nothing is written, and
        # closed_reason stays, as this never writes it. An id another tenant's proposal has writes
        # nothing and raises AnotherTenantsRowError.
        async with db.execute(
            """INSERT INTO slo_proposals
                 (id, tenant_id, agent_id, service_name, operation_name, slo_type,
                  proposed_target, reasoning, observed_baseline, headroom_pct,
                  created_at, updated_at, status, snoozed_until,
                  provisional, data_hours, rechecked_at, previous_target, risk, met_pct,
                  target_edited, decided_by, decided_at, slo_id,
                  latency_objective, observed_share, observed_share_from, observed_share_days, agent_target,
                  worded_by)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NOW(), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                 status=excluded.status,
                 snoozed_until=excluded.snoozed_until,
                 reasoning=excluded.reasoning,
                 proposed_target=excluded.proposed_target,
                 observed_baseline=excluded.observed_baseline,
                 headroom_pct=excluded.headroom_pct,
                 provisional=excluded.provisional,
                 data_hours=excluded.data_hours,
                 rechecked_at=excluded.rechecked_at,
                 previous_target=excluded.previous_target,
                 risk=excluded.risk,
                 met_pct=excluded.met_pct,
                 target_edited=excluded.target_edited,
                 decided_by=excluded.decided_by,
                 decided_at=excluded.decided_at,
                 slo_id=excluded.slo_id,
                 latency_objective=excluded.latency_objective,
                 observed_share=excluded.observed_share,
                 observed_share_from=excluded.observed_share_from,
                 observed_share_days=excluded.observed_share_days,
                 agent_target=excluded.agent_target,
                 worded_by=excluded.worded_by,
                 updated_at=NOW()
               WHERE slo_proposals.tenant_id = excluded.tenant_id AND slo_proposals.status <> 'expired'""",
            (
                proposal.id,
                tenant_id,
                proposal.agent_id,
                proposal.service_name,
                proposal.operation_name,
                proposal.slo_type.value,
                proposal.proposed_target,
                proposal.reasoning,
                proposal.observed_baseline,
                proposal.headroom_pct,
                proposal.created_at,
                proposal.status,
                proposal.snoozed_until,
                proposal.provisional,
                proposal.data_hours,
                proposal.rechecked_at,
                proposal.previous_target,
                ProposalRisk(proposal.risk).value,
                proposal.met_pct,
                proposal.target_edited,
                proposal.decided_by,
                proposal.decided_at,
                proposal.slo_id,
                proposal.latency_objective,
                proposal.observed_share,
                proposal.observed_share_from,
                proposal.observed_share_days,
                proposal.agent_target,
                proposal.worded_by.value if proposal.worded_by is not None else None,
            ),
        ) as cur:
            written = cur.rowcount
        await db.commit()
        await refuse_another_tenants_row(db, written, "slo_proposals", proposal.id, tenant_id)

    async def list_slo_proposals(
        self,
        db: Any,
        tenant_id: str,
        status: str | None = None,
        *,
        limit: int | None = None,
        offset: int = 0,
        sort_by: str | None = None,
        sort_order: str = "desc",
    ) -> list[SloProposal]:
        where_parts: list[str] = ["tenant_id = ?"]
        params: list[object] = [tenant_id]
        if status:
            where_parts.append("status = ?")
            params.append(status)
        where_clause = "WHERE " + " AND ".join(where_parts)
        order = _order_clause(
            _PROPOSAL_SORT_COLUMNS, sort_by, sort_order, "created_at DESC"
        )
        if sort_by == "decided_at":
            order += " NULLS LAST"  # never decided: after every decision, either way
        sql = f"SELECT * FROM slo_proposals {where_clause} {order}"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])
        async with db.execute(sql, params) as cur:
            rows = await cur.fetchall()
        return [self._row_to_proposal(r) for r in rows]

    async def count_slo_proposals(
        self, db: Any, tenant_id: str, *, status: str | None = None
    ) -> int:
        where_parts: list[str] = ["tenant_id = ?"]
        params: list[object] = [tenant_id]
        if status:
            where_parts.append("status = ?")
            params.append(status)
        where_clause = "WHERE " + " AND ".join(where_parts)
        sql = f"SELECT COUNT(*) FROM slo_proposals {where_clause}"
        async with db.execute(sql, params) as cur:
            row = await cur.fetchone()
        return row[0] if row else 0

    async def get_slo_proposal(
        self, db: Any, tenant_id: str, proposal_id: str
    ) -> SloProposal | None:
        async with db.execute(
            "SELECT * FROM slo_proposals WHERE tenant_id = ? AND id = ?", (tenant_id, proposal_id)
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        return self._row_to_proposal(row)

    async def claim_slo_proposal(self, db: Any, tenant_id: str, proposal: SloProposal) -> bool:
        """Save ``proposal`` as approved (decided_by, decided_at, slo_id, and its target and
        objective with the headroom, backtest, share and risk that follow them) only if it is still pending;
        False, changing nothing, when it is not.

        Run in the accept's transaction: a second accept of the same proposal waits on
        this row's lock, then finds it approved.
        """
        async with db.execute(
            """UPDATE slo_proposals SET
                 status = 'approved', decided_by = ?, decided_at = ?, slo_id = ?,
                 proposed_target = ?, target_edited = ?, headroom_pct = ?, met_pct = ?, risk = ?,
                 latency_objective = ?, observed_share = ?, observed_share_from = ?, observed_share_days = ?,
                 updated_at = NOW()
               WHERE tenant_id = ? AND id = ? AND status = 'pending'
               RETURNING id""",
            (
                proposal.decided_by,
                proposal.decided_at,
                proposal.slo_id,
                proposal.proposed_target,
                proposal.target_edited,
                proposal.headroom_pct,
                proposal.met_pct,
                ProposalRisk(proposal.risk).value,
                proposal.latency_objective,
                proposal.observed_share,
                proposal.observed_share_from,
                proposal.observed_share_days,
                tenant_id,
                proposal.id,
            ),
        ) as cur:
            return await cur.fetchone() is not None

    async def backfill_proposal_slo_ids(self, db: Any) -> int:
        """Link approved proposals accepted before ``slo_id`` was recorded to the SLO
        their accept created, each within its own tenant; returns how many were linked.

            1. their ``accept_slo_proposal`` audit entry's ``input_data.slo_id``
               (idx_audit_accept_proposal: the read touches accept entries only)
            2. else the one SLO the proposal could have become: same service,
               operation and type, created by the proposing agent (an accept-all
               duplicate, or an accept from before accepts were audited)
            3. else none: ``slo_id`` = UNLINKED_SLO_ID marks it checked

        A removed SLO is still linked: this is the history of what the accept created.

        Every approved proposal ends linked or marked, and every accept since records
        ``slo_id`` itself, so a later start finds nothing to do and reads no audit
        rows. Only fills NULLs and never deletes: safe from two workers at once.
        """
        async with db.execute(
            "SELECT tenant_id, id, created_at FROM slo_proposals WHERE status = 'approved' AND slo_id IS NULL"
        ) as cur:
            missing = await cur.fetchall()
        waiting: dict[str, set[str]] = defaultdict(set)
        since: dict[str, datetime] = {}
        for r in missing:
            waiting[r["tenant_id"]].add(r["id"])
            since[r["tenant_id"]] = min(r["created_at"], since.get(r["tenant_id"], r["created_at"]))

        filled = 0
        for tenant_id, proposal_ids in waiting.items():
            # Accepted after it was proposed (a day's slack for clock skew).
            async with db.execute(
                """SELECT input_data FROM audit_entries
                   WHERE tenant_id = ? AND action_type = 'accept_slo_proposal' AND timestamp >= ?
                   ORDER BY timestamp, id""",
                (tenant_id, _stored_time(since[tenant_id] - timedelta(days=1))),
            ) as cur:
                rows = await cur.fetchall()
            found: dict[str, str] = {}
            for r in rows:
                accepted = _json_object(r["input_data"])
                proposal_id, slo_id = accepted.get("proposal_id"), accepted.get("slo_id")
                if proposal_id in proposal_ids and isinstance(slo_id, str) and slo_id:
                    found.setdefault(str(proposal_id), slo_id)  # the first accept
            unaudited = sorted(proposal_ids - found.keys())
            if unaudited:
                async with db.execute(
                    """SELECT p.id, MIN(s.id) AS slo_id FROM slo_proposals p
                       JOIN slos s ON s.tenant_id = p.tenant_id AND s.service_name = p.service_name
                         AND s.operation_name = p.operation_name AND s.slo_type = p.slo_type
                         AND s.created_by = p.agent_id
                       WHERE p.tenant_id = ? AND p.id = ANY(?)
                       GROUP BY p.id HAVING COUNT(*) = 1""",
                    (tenant_id, unaudited),
                ) as cur:
                    found.update({r["id"]: r["slo_id"] for r in await cur.fetchall()})
            await db.executemany(
                """UPDATE slo_proposals SET slo_id = ?
                   WHERE tenant_id = ? AND id = ? AND status = 'approved' AND slo_id IS NULL""",
                [(found.get(proposal_id, UNLINKED_SLO_ID), tenant_id, proposal_id) for proposal_id in sorted(proposal_ids)],
            )
            filled += len(found)
        return filled

    def _row_to_proposal(self, r: Any) -> SloProposal:
        return SloProposal(
            id=r["id"],
            agent_id=r["agent_id"],
            service_name=r["service_name"],
            operation_name=r["operation_name"],
            slo_type=SloType(r["slo_type"]),
            proposed_target=r["proposed_target"],
            reasoning=r["reasoning"],
            observed_baseline=r["observed_baseline"],
            headroom_pct=r["headroom_pct"],
            created_at=r["created_at"],
            updated_at=r.get("updated_at"),
            status=r["status"],
            snoozed_until=r.get("snoozed_until"),
            provisional=bool(r.get("provisional", True)),
            data_hours=float(r.get("data_hours") or 0.0),
            rechecked_at=r.get("rechecked_at"),
            previous_target=r.get("previous_target"),
            risk=ProposalRisk(r.get("risk") or ProposalRisk.RISKY.value),
            met_pct=r.get("met_pct"),
            target_edited=bool(r.get("target_edited", False)),
            decided_by=r.get("decided_by"),
            decided_at=r.get("decided_at"),
            slo_id=r.get("slo_id") or None,  # UNLINKED_SLO_ID: checked, no SLO to link
            latency_objective=r["latency_objective"],
            observed_share=r.get("observed_share"),
            observed_share_from=r.get("observed_share_from"),
            observed_share_days=r.get("observed_share_days"),
            closed_reason=r.get("closed_reason"),
            agent_target=r.get("agent_target"),
            worded_by=_worded_by(r.get("worded_by")),
        )

    # ------------------------------------------------------------------
    # SLO Coverage Map (for agent insights)
    # ------------------------------------------------------------------

    async def get_slo_coverage_map(self, db: Any, tenant_id: str) -> list[dict]:
        """Return per-operation SLO coverage with metrics.

        LEFT JOINs operations -> services -> slos to show which operations
        have availability and/or latency SLOs. Operations that aren't entry
        points (INTERNAL work, calls out) aren't gaps, so they're left out
        unless they already have an SLO.
        """
        non_entry = sorted(NON_ENTRY_SPAN_KINDS)
        placeholders = ", ".join("?" for _ in non_entry)
        sql = f"""
            SELECT
                o.service_name,
                s.tier,
                o.name AS operation_name,
                o.latency_p50_ms,
                o.latency_p99_ms,
                o.error_rate,
                o.throughput_rpm,
                MAX(CASE WHEN sl.slo_type = 'availability' THEN sl.id END) AS avail_slo_id,
                MAX(CASE WHEN sl.slo_type = 'availability' THEN sl.target END) AS avail_target,
                MAX(CASE WHEN sl.slo_type = 'latency' THEN sl.id END) AS lat_slo_id,
                MAX(CASE WHEN sl.slo_type = 'latency' THEN sl.target END) AS lat_target,
                MAX(CASE WHEN sl.slo_type = 'latency' THEN sl.latency_objective END) AS lat_objective
            FROM operations o
            JOIN services s ON o.service_name = s.name AND s.tenant_id = ?
            LEFT JOIN slos sl
                ON sl.service_name = o.service_name
                AND sl.operation_name = o.name
                AND sl.tenant_id = ?
                AND sl.removed_at IS NULL
            WHERE o.tenant_id = ?
              AND (o.span_kind NOT IN ({placeholders}) OR sl.id IS NOT NULL)
            GROUP BY o.service_name, s.tier, o.name,
                     o.latency_p50_ms, o.latency_p99_ms,
                     o.error_rate, o.throughput_rpm
            ORDER BY
                CASE s.tier WHEN 'critical' THEN 1
                            WHEN 'standard' THEN 2
                            ELSE 3 END,
                o.service_name, o.name
        """
        async with db.execute(sql, (tenant_id, tenant_id, tenant_id, *non_entry)) as cur:
            rows = await cur.fetchall()
        return [
            {
                "service_name": r["service_name"],
                "tier": service_tier(r["tier"]),  # a row saved before tiers were checked reads as Service does
                "operation_name": r["operation_name"],
                "latency_p50_ms": r["latency_p50_ms"],
                "latency_p99_ms": r["latency_p99_ms"],
                "error_rate": r["error_rate"],
                "throughput_rpm": r["throughput_rpm"],
                "avail_slo_id": r["avail_slo_id"],
                "avail_target": r["avail_target"],
                "lat_slo_id": r["lat_slo_id"],
                "lat_target": r["lat_target"],
                "lat_objective": r["lat_objective"],
            }
            for r in rows
        ]


def _worded_by(value: object) -> WordedBy | None:
    """A stored worded_by; None for one not said, or a value this version doesn't know."""
    try:
        return WordedBy(value) if value else None
    except ValueError:
        return None
