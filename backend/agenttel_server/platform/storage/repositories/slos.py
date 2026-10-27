"""SLO, SLO Budget, and SLO Proposal CRUD repository."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from agenttel_server.models.service import NON_ENTRY_SPAN_KINDS
from agenttel_server.models.slo import ProposalRisk, SloBudget, SloDefinition, SloProposal, SloType

# Allowed sort columns -- used to prevent SQL injection
_SLO_SORT_COLUMNS = {"id", "name", "service_name", "slo_type", "target", "created_at"}
# Budget columns live in slo_budgets; sorted via the LEFT JOIN with NULLS LAST.
_SLO_BUDGET_SORT_COLUMNS = {"burn_rate", "budget_remaining", "budget_minutes_remaining"}
_PROPOSAL_SORT_COLUMNS = {
    "id", "service_name", "slo_type", "proposed_target", "created_at", "status",
}


def _budget(row: Any) -> SloBudget:
    """An ``slo_budgets`` row as an SloBudget."""
    return SloBudget(
        slo_id=row["slo_id"],
        budget_remaining=row["budget_remaining"],
        burn_rate=row["burn_rate"],
        budget_minutes_remaining=row["budget_minutes_remaining"],
        computed_at=datetime.fromisoformat(row["computed_at"]),
        has_data=row["has_data"],
        covered_from=datetime.fromisoformat(row["covered_from"]) if row["covered_from"] else None,
        warming_up=bool(row["warming_up"]),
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
        # clock skew. `created_at` is preserved across UPDATE.
        await db.execute(
            """INSERT INTO slos
                 (id, tenant_id, name, service_name, operation_name, slo_type, target,
                  window_days, created_at, updated_at, created_by)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NOW(), ?)
               ON CONFLICT(id) DO UPDATE SET
                 name=excluded.name, target=excluded.target,
                 window_days=excluded.window_days,
                 updated_at=NOW()""",
            (
                slo.id,
                tenant_id,
                slo.name,
                slo.service_name,
                slo.operation_name,
                slo.slo_type.value,
                slo.target,
                slo.window_days,
                slo.created_at,
                slo.created_by,
            ),
        )
        await db.commit()

    async def get_slo(
        self, db: Any, tenant_id: str, slo_id: str
    ) -> SloDefinition | None:
        async with db.execute("SELECT * FROM slos WHERE tenant_id = ? AND id = ?", (tenant_id, slo_id)) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        return self._row_to_slo(row)

    _UPDATABLE_FIELDS = ("name", "target", "window_days", "slo_type")

    async def update_slo(
        self, db: Any, tenant_id: str, slo_id: str, fields: dict[str, Any]
    ) -> SloDefinition | None:
        """Partial UPDATE of an SLO. Returns the updated row, or None if not found.

        Only `name`, `target`, `window_days`, `slo_type` may be updated.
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
        sql = f"UPDATE slos SET {set_clause} WHERE tenant_id = ? AND id = ? RETURNING *"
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
    ) -> list[SloDefinition]:
        where_parts: list[str] = ["tenant_id = ?"]
        params: list[object] = [tenant_id]
        if service_name:
            where_parts.append("service_name = ?")
            params.append(service_name)
        if slo_type:
            where_parts.append("slo_type = ?")
            params.append(slo_type)
        where_clause = "WHERE " + " AND ".join(where_parts)
        order = _order_clause(_SLO_SORT_COLUMNS, sort_by, sort_order, "created_at ASC")
        sql = f"SELECT * FROM slos {where_clause} {order}"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])
        async with db.execute(sql, params) as cur:
            rows = await cur.fetchall()
        return [self._row_to_slo(r) for r in rows]

    async def count_slos(
        self,
        db: Any,
        tenant_id: str,
        *,
        service_name: str | None = None,
        slo_type: str | None = None,
        search: str | None = None,
    ) -> int:
        where_parts: list[str] = ["tenant_id = ?"]
        params: list[object] = [tenant_id]
        if service_name:
            where_parts.append("service_name = ?")
            params.append(service_name)
        if slo_type:
            where_parts.append("slo_type = ?")
            params.append(slo_type)
        if search:
            where_parts.append("(LOWER(name) LIKE ? OR LOWER(service_name) LIKE ?)")
            pattern = f"%{search.lower()}%"
            params.extend([pattern, pattern])
        where_clause = "WHERE " + " AND ".join(where_parts)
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
        where_parts: list[str] = ["s.tenant_id = ?"]
        params: list[object] = [tenant_id]
        if service_name:
            where_parts.append("s.service_name = ?")
            params.append(service_name)
        if slo_type:
            where_parts.append("s.slo_type = ?")
            params.append(slo_type)
        if search:
            where_parts.append("(LOWER(s.name) LIKE ? OR LOWER(s.service_name) LIKE ?)")
            pattern = f"%{search.lower()}%"
            params.extend([pattern, pattern])
        where_clause = "WHERE " + " AND ".join(where_parts)
        sql = f"""
            SELECT
              COUNT(*) FILTER (WHERE b.has_data AND b.burn_rate > 1.0) AS burning,
              COUNT(*) FILTER (WHERE b.has_data AND b.burn_rate <= 1.0) AS healthy,
              COUNT(*) FILTER (WHERE NOT COALESCE(b.has_data, FALSE)) AS no_data
            FROM slos s
            LEFT JOIN slo_budgets b ON b.slo_id = s.id
            {where_clause}
        """
        async with db.execute(sql, params) as cur:
            row = await cur.fetchone()
        if row is None:
            return {"burning": 0, "healthy": 0, "no_data": 0}
        return {
            "burning": int(row["burning"] or 0),
            "healthy": int(row["healthy"] or 0),
            "no_data": int(row["no_data"] or 0),
        }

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
        An SLO with no budget yet, or whose window had no requests, has null
        budget columns and ``budget_has_data`` False ("No data", #143); it
        sorts after measured SLOs whichever way the budget column is sorted.

        Filters: service_name, slo_type, search (matches name OR service_name).
        Sort: SLO columns (s.*) or budget columns (b.*) with NULLS LAST for budgets.
        """
        where_parts: list[str] = ["s.tenant_id = ?"]
        params: list[object] = [tenant_id]
        if service_name:
            where_parts.append("s.service_name = ?")
            params.append(service_name)
        if slo_type:
            where_parts.append("s.slo_type = ?")
            params.append(slo_type)
        if search:
            where_parts.append("(LOWER(s.name) LIKE ? OR LOWER(s.service_name) LIKE ?)")
            pattern = f"%{search.lower()}%"
            params.extend([pattern, pattern])
        where_clause = "WHERE " + " AND ".join(where_parts)

        direction = "ASC" if sort_order.lower() == "asc" else "DESC"
        if sort_by and sort_by in _SLO_BUDGET_SORT_COLUMNS:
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
                   s.target, s.window_days, s.created_at, s.updated_at, s.created_by,
                   CASE WHEN b.has_data THEN b.burn_rate END AS burn_rate,
                   CASE WHEN b.has_data THEN b.budget_remaining END AS budget_remaining,
                   CASE WHEN b.has_data THEN b.budget_minutes_remaining END AS budget_minutes_remaining,
                   b.computed_at AS budget_computed_at,
                   COALESCE(b.has_data, FALSE) AS budget_has_data,
                   CASE WHEN b.has_data THEN b.covered_from END AS budget_covered_from,
                   COALESCE(b.has_data AND b.warming_up, FALSE) AS budget_warming_up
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
            }
            for r in rows
        ]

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
            created_at=r["created_at"],
            updated_at=r.get("updated_at"),
            created_by=r["created_by"],
        )

    # ------------------------------------------------------------------
    # SLO Budgets (no tenant_id — references slos table)
    # ------------------------------------------------------------------

    async def save_slo_budget(
        self, db: Any, tenant_id: str, budget: SloBudget
    ) -> None:
        await db.execute(
            """INSERT INTO slo_budgets
                 (slo_id, budget_remaining, burn_rate, budget_minutes_remaining, computed_at, has_data,
                  covered_from, warming_up)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(slo_id) DO UPDATE SET
                 budget_remaining=excluded.budget_remaining,
                 burn_rate=excluded.burn_rate,
                 budget_minutes_remaining=excluded.budget_minutes_remaining,
                 computed_at=excluded.computed_at,
                 has_data=excluded.has_data,
                 covered_from=excluded.covered_from,
                 warming_up=excluded.warming_up""",
            (
                budget.slo_id,
                budget.budget_remaining,
                budget.burn_rate,
                budget.budget_minutes_remaining,
                budget.computed_at.isoformat(),
                budget.has_data,
                budget.covered_from.isoformat() if budget.covered_from else None,
                budget.warming_up,
            ),
        )
        await db.commit()

    async def get_slo_budget(
        self, db: Any, tenant_id: str, slo_id: str
    ) -> SloBudget | None:
        async with db.execute(
            """SELECT b.* FROM slo_budgets b
               JOIN slos s ON b.slo_id = s.id
               WHERE s.tenant_id = ? AND b.slo_id = ?""",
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
               WHERE s.tenant_id = ?""",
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
        await db.execute(
            """INSERT INTO slo_proposals
                 (id, tenant_id, agent_id, service_name, operation_name, slo_type,
                  proposed_target, reasoning, observed_baseline, headroom_pct,
                  created_at, updated_at, status, snoozed_until,
                  provisional, data_hours, rechecked_at, previous_target, risk, met_pct,
                  target_edited)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NOW(), ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                 updated_at=NOW()""",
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
            ),
        )
        await db.commit()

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
        )

    # ------------------------------------------------------------------
    # SLO Coverage Map (for agent insights)
    # ------------------------------------------------------------------

    async def get_slo_coverage_map(self, db: Any, tenant_id: str) -> list[dict]:
        """Return per-operation SLO coverage with metrics.

        LEFT JOINs operations -> services -> slos to show which operations
        have availability and/or latency SLOs. Operations that aren't entry
        points (INTERNAL work, calls out) aren't gaps, so they're left out
        unless they already have an SLO (#187).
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
                MAX(CASE WHEN sl.slo_type = 'latency' THEN sl.target END) AS lat_target
            FROM operations o
            JOIN services s ON o.service_name = s.name AND s.tenant_id = ?
            LEFT JOIN slos sl
                ON sl.service_name = o.service_name
                AND sl.operation_name = o.name
                AND sl.tenant_id = ?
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
                "tier": r["tier"],
                "operation_name": r["operation_name"],
                "latency_p50_ms": r["latency_p50_ms"],
                "latency_p99_ms": r["latency_p99_ms"],
                "error_rate": r["error_rate"],
                "throughput_rpm": r["throughput_rpm"],
                "avail_slo_id": r["avail_slo_id"],
                "avail_target": r["avail_target"],
                "lat_slo_id": r["lat_slo_id"],
                "lat_target": r["lat_target"],
            }
            for r in rows
        ]
