"""Agent settings repository — each tenant's desired state for each agent.

The API writes a row when someone starts, stops or reconfigures an agent;
the scheduler reads them all every tick. A missing row means the agent's
built-in defaults.
"""

from __future__ import annotations

import json

from agenttel_server.models.agent import AgentConfig

_COLUMNS = "tenant_id, agent_id, enabled, policy, loop_interval_seconds, params"


def _config(row) -> AgentConfig:
    params = json.loads(row[5]) if isinstance(row[5], str) else row[5]
    return AgentConfig(
        enabled=row[2],
        policy=row[3],
        loop_interval_seconds=row[4],
        # A row saved when this key could name another tenant: an agent works for the one in context.
        params={key: value for key, value in params.items() if key != "tenant_id"},
    )


class AgentSettingsRepository:
    """Persistent per-tenant agent settings."""

    async def list_settings(self, db, tenant_id: str) -> dict[str, AgentConfig]:
        """One tenant's saved settings, by agent id."""
        async with db.execute(
            f"SELECT {_COLUMNS} FROM agent_settings WHERE tenant_id = ?", (tenant_id,),
        ) as cur:
            rows = await cur.fetchall()
        return {row[1]: _config(row) for row in rows}

    async def list_all_settings(self, db) -> dict[tuple[str, str], AgentConfig]:
        """Every tenant's saved settings, by (tenant id, agent id). For the scheduler."""
        async with db.execute(f"SELECT {_COLUMNS} FROM agent_settings") as cur:
            rows = await cur.fetchall()
        return {(row[0], row[1]): _config(row) for row in rows}

    async def save_settings(
        self, db, tenant_id: str, agent_id: str, config: AgentConfig, updated_by: str | None,
    ) -> None:
        await db.execute(
            """INSERT INTO agent_settings
                 (tenant_id, agent_id, enabled, policy, loop_interval_seconds, params, updated_at, updated_by)
               VALUES (?, ?, ?, ?, ?, ?::jsonb, now(), ?)
               ON CONFLICT (tenant_id, agent_id) DO UPDATE SET
                 enabled = excluded.enabled,
                 policy = excluded.policy,
                 loop_interval_seconds = excluded.loop_interval_seconds,
                 params = excluded.params,
                 updated_at = excluded.updated_at,
                 updated_by = excluded.updated_by""",
            (
                tenant_id, agent_id, config.enabled, config.policy,
                config.loop_interval_seconds, json.dumps(config.params), updated_by,
            ),
        )
        await db.commit()
