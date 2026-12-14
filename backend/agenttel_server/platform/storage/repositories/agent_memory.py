"""Agent memory repository — one row per (tenant, agent, key), value as JSONB."""

from __future__ import annotations

import json
from typing import Any


def _encode(value: object) -> str:
    return json.dumps(value, default=str)


def _decode(value: Any) -> object:
    return json.loads(value) if isinstance(value, str) else value


class AgentMemoryRepository:
    """Persistent key-value memory for agents."""

    async def load(
        self, db: Any, agent_id: str, tenant_id: str | None = None,
    ) -> dict[str, dict[str, object]]:
        """An agent's keys by tenant: all tenants (startup), or one."""
        sql = "SELECT tenant_id, key, value FROM agent_memory WHERE agent_id = ?"
        params: list[object] = [agent_id]
        if tenant_id is not None:
            sql += " AND tenant_id = ?"
            params.append(tenant_id)
        async with db.execute(sql, params) as cur:
            rows = await cur.fetchall()
        stores: dict[str, dict[str, object]] = {}
        for row in rows:
            stores.setdefault(row[0], {})[row[1]] = _decode(row[2])
        if tenant_id is not None:
            stores.setdefault(tenant_id, {})
        return stores

    async def load_prefix(
        self, db: Any, agent_id: str, tenant_id: str, prefix: str,
    ) -> dict[str, object]:
        """One tenant's keys of an agent that start with ``prefix``, by key."""
        async with db.execute(
            "SELECT key, value FROM agent_memory WHERE tenant_id = ? AND agent_id = ? AND starts_with(key, ?)",
            (tenant_id, agent_id, prefix),
        ) as cur:
            rows = await cur.fetchall()
        return {row[0]: _decode(row[1]) for row in rows}

    async def save(
        self, db: Any, tenant_id: str, agent_id: str, items: dict[str, object],
    ) -> None:
        """Upsert keys for one tenant and agent."""
        await db.executemany(
            """INSERT INTO agent_memory (tenant_id, agent_id, key, value, updated_at)
               VALUES (?, ?, ?, ?::jsonb, now())
               ON CONFLICT (tenant_id, agent_id, key) DO UPDATE SET
                 value = excluded.value, updated_at = excluded.updated_at""",
            [(tenant_id, agent_id, key, _encode(value)) for key, value in items.items()],
        )

    async def insert_missing(
        self, db: Any, tenant_id: str, agent_id: str, items: dict[str, object],
    ) -> int:
        """Insert keys that aren't stored yet; never overwrite. Returns how many."""
        async with db.execute(
            """INSERT INTO agent_memory (tenant_id, agent_id, key, value)
               SELECT ?, ?, key, value FROM jsonb_each(?::jsonb)
               ON CONFLICT (tenant_id, agent_id, key) DO NOTHING""",
            (tenant_id, agent_id, _encode(items)),
        ) as cur:
            return cur.rowcount
