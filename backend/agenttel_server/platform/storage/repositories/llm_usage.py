"""LLM usage tracking repository."""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


class LLMUsageRepository:
    """Persistent storage for LLM call usage and costs."""

    async def save_llm_usage(self, db, tenant_id: str, record: dict) -> None:
        """Insert a single LLM usage record."""
        await db.execute(
            """INSERT INTO llm_usage
                 (id, tenant_id, agent_id, action_type, model, provider,
                  input_tokens, output_tokens, total_tokens, cost_usd,
                  latency_ms, success, created_at, cycle_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                record["id"],
                tenant_id,
                record.get("agent_id", "unknown"),
                record.get("action_type", ""),
                record.get("model", ""),
                record.get("provider", ""),
                int(record.get("input_tokens", 0)),
                int(record.get("output_tokens", 0)),
                int(record.get("total_tokens", 0)),
                float(record.get("cost_usd", 0.0)),
                float(record.get("latency_ms", 0.0)),
                1 if record.get("success", True) else 0,
                record["created_at"],
                record.get("cycle_id"),
            ),
        )
        await db.commit()

    async def list_usage(
        self,
        db,
        tenant_id: str,
        *,
        agent_id: str | None = None,
        model: str | None = None,
        since: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict]:
        """List LLM usage records with optional filters."""
        where = ["tenant_id = ?"]
        params: list[object] = [tenant_id]
        if agent_id:
            where.append("agent_id = ?")
            params.append(agent_id)
        if model:
            where.append("model = ?")
            params.append(model)
        if since:
            where.append("created_at >= ?")
            params.append(since)

        sql = f"SELECT * FROM llm_usage WHERE {' AND '.join(where)} ORDER BY created_at DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        async with db.execute(sql, params) as cur:
            rows = await cur.fetchall()
        return [self._row_to_dict(r) for r in rows]

    async def get_usage_summary(
        self,
        db,
        tenant_id: str,
        *,
        agent_id: str | None = None,
        since: str | None = None,
    ) -> dict:
        """Get aggregated usage summary.

        Calls count failed ones too (they record no tokens and no cost); the
        average latency is of the calls that answered, since a failed call's
        time includes its retries.
        """
        where = ["tenant_id = ?"]
        params: list[object] = [tenant_id]
        if agent_id:
            where.append("agent_id = ?")
            params.append(agent_id)
        if since:
            where.append("created_at >= ?")
            params.append(since)

        sql = f"""
            SELECT
                COUNT(*) as total_calls,
                COALESCE(SUM(input_tokens), 0) as total_input_tokens,
                COALESCE(SUM(output_tokens), 0) as total_output_tokens,
                COALESCE(SUM(total_tokens), 0) as total_tokens,
                COALESCE(SUM(cost_usd), 0.0) as total_cost_usd,
                COALESCE(AVG(CASE WHEN success = 1 THEN latency_ms END), 0.0) as avg_latency_ms,
                COALESCE(SUM(CASE WHEN success = 1 THEN 1 ELSE 0 END), 0) as successful_calls,
                COALESCE(SUM(CASE WHEN success = 0 THEN 1 ELSE 0 END), 0) as failed_calls
            FROM llm_usage
            WHERE {' AND '.join(where)}
        """
        async with db.execute(sql, params) as cur:
            row = await cur.fetchone()
        if row is None:
            return {
                "total_calls": 0, "total_input_tokens": 0, "total_output_tokens": 0,
                "total_tokens": 0, "total_cost_usd": 0.0, "avg_latency_ms": 0.0,
                "successful_calls": 0, "failed_calls": 0,
            }
        return dict(row)

    async def get_cost_by_agent(
        self, db, tenant_id: str, *, since: str | None = None,
    ) -> list[dict]:
        """Get cost breakdown grouped by agent."""
        where = ["tenant_id = ?"]
        params: list[object] = [tenant_id]
        if since:
            where.append("created_at >= ?")
            params.append(since)

        sql = f"""
            SELECT agent_id,
                   COUNT(*) as call_count,
                   COALESCE(SUM(total_tokens), 0) as total_tokens,
                   COALESCE(SUM(cost_usd), 0.0) as total_cost_usd
            FROM llm_usage
            WHERE {' AND '.join(where)}
            GROUP BY agent_id
            ORDER BY total_cost_usd DESC
        """
        async with db.execute(sql, params) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def get_cost_by_model(
        self, db, tenant_id: str, *, since: str | None = None,
    ) -> list[dict]:
        """Get cost breakdown grouped by model."""
        where = ["tenant_id = ?"]
        params: list[object] = [tenant_id]
        if since:
            where.append("created_at >= ?")
            params.append(since)

        sql = f"""
            SELECT model, provider,
                   COUNT(*) as call_count,
                   COALESCE(SUM(total_tokens), 0) as total_tokens,
                   COALESCE(SUM(cost_usd), 0.0) as total_cost_usd
            FROM llm_usage
            WHERE {' AND '.join(where)}
            GROUP BY model, provider
            ORDER BY total_cost_usd DESC
        """
        async with db.execute(sql, params) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def get_daily_cost(
        self, db, tenant_id: str, *, since: str | None = None,
    ) -> list[dict]:
        """Get daily cost breakdown."""
        where = ["tenant_id = ?"]
        params: list[object] = [tenant_id]
        if since:
            where.append("created_at >= ?")
            params.append(since)

        sql = f"""
            SELECT DATE(created_at)::text as date,
                   COUNT(*) as call_count,
                   COALESCE(SUM(total_tokens), 0) as total_tokens,
                   COALESCE(SUM(cost_usd), 0.0) as total_cost_usd
            FROM llm_usage
            WHERE {' AND '.join(where)}
            GROUP BY DATE(created_at)
            ORDER BY date DESC
        """
        async with db.execute(sql, params) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    @staticmethod
    def _row_to_dict(row) -> dict:
        d = dict(row)
        d["success"] = bool(d.get("success", 0))
        return d
