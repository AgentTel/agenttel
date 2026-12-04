"""Deploy freeze repository — one row per freeze, at most one active per service."""

from __future__ import annotations

import json
from typing import Any

from ulid import ULID

from agenttel_server.models.deployment import DeployFreeze

_COLUMNS = "id, service_name, reason, started_at, started_by, lifted_at, lifted_by, sli_sets"


def _freeze(row: Any) -> DeployFreeze:
    return DeployFreeze(
        id=row[0], service_name=row[1], reason=row[2], started_at=row[3],
        started_by=row[4], lifted_at=row[5], lifted_by=row[6],
        sli_sets=json.loads(row[7]) if row[7] else None,
    )


class DeployFreezeRepository:
    """Start, lift and list deploy freezes for a tenant."""

    async def start(
        self, db: Any, tenant_id: str, service: str, reason: str, started_by: str,
        *, sli_sets: dict[str, str] | None = None,
    ) -> tuple[DeployFreeze, bool]:
        """Freeze ``service``; returns (the active freeze, whether this call started it)."""
        async with db.execute(
            f"""INSERT INTO deploy_freezes (id, tenant_id, service_name, reason, started_by, sli_sets)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (tenant_id, service_name) WHERE lifted_at IS NULL DO NOTHING
                RETURNING {_COLUMNS}""",
            (str(ULID()), tenant_id, service, reason, started_by, json.dumps(sli_sets) if sli_sets is not None else None),
        ) as cur:
            row = await cur.fetchone()
        if row is not None:
            return _freeze(row), True
        active = await self.get_active(db, tenant_id, service)
        assert active is not None  # the conflict was with this active freeze
        return active, False

    async def lift(
        self, db: Any, tenant_id: str, service: str, lifted_by: str, *, freeze_id: str | None = None,
    ) -> DeployFreeze | None:
        """Lift the active freeze on ``service``; None if there wasn't one. ``freeze_id``: only if it's that one."""
        only = " AND id = ?" if freeze_id is not None else ""
        async with db.execute(
            f"""UPDATE deploy_freezes SET lifted_at = now(), lifted_by = ?
                WHERE tenant_id = ? AND service_name = ? AND lifted_at IS NULL{only}
                RETURNING {_COLUMNS}""",
            (lifted_by, tenant_id, service, *((freeze_id,) if freeze_id is not None else ())),
        ) as cur:
            row = await cur.fetchone()
        return None if row is None else _freeze(row)

    async def get_active(self, db: Any, tenant_id: str, service: str) -> DeployFreeze | None:
        async with db.execute(
            f"SELECT {_COLUMNS} FROM deploy_freezes WHERE tenant_id = ? AND service_name = ? AND lifted_at IS NULL",
            (tenant_id, service),
        ) as cur:
            row = await cur.fetchone()
        return None if row is None else _freeze(row)

    async def list_since(self, db: Any, tenant_id: str, since: Any) -> list[DeployFreeze]:
        """Freezes active at any time since ``since`` (still active, or lifted after it), oldest first."""
        async with db.execute(
            f"SELECT {_COLUMNS} FROM deploy_freezes WHERE tenant_id = ? "
            "AND (lifted_at IS NULL OR lifted_at >= ?) ORDER BY started_at",
            (tenant_id, since),
        ) as cur:
            rows = await cur.fetchall()
        return [_freeze(r) for r in rows]

    async def list_active(self, db: Any, tenant_id: str) -> list[DeployFreeze]:
        async with db.execute(
            f"SELECT {_COLUMNS} FROM deploy_freezes WHERE tenant_id = ? AND lifted_at IS NULL ORDER BY started_at",
            (tenant_id,),
        ) as cur:
            rows = await cur.fetchall()
        return [_freeze(r) for r in rows]
