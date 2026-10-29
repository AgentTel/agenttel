"""Deployment repository: every recorded deploy, per tenant (#219)."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from agenttel_server.models.deployment import Deployment, DeploymentSource

_COLUMNS = "id, service, version, previous_version, environment, deployed_at, source"

# How many of a service's latest deploys seed the versions it has run.
VERSION_HISTORY_ROWS = 200


def _deployment(row: Any) -> Deployment:
    return Deployment(
        id=row[0], service=row[1], version=row[2], previous_version=row[3],
        environment=row[4], deployed_at=row[5], source=DeploymentSource(row[6]),
    )


class DeploymentRepository:
    """Record and list a tenant's deploys."""

    async def record(self, db: Any, tenant_id: str, d: Deployment) -> Deployment:
        """Insert ``d``. Without a ``previous_version``, it is the version of the
        service's latest deploy at or before ``d.deployed_at`` (None if there is none)."""
        async with db.execute(
            f"""INSERT INTO deployments
                  (id, tenant_id, service, version, previous_version, environment, deployed_at, source)
                VALUES (?, ?, ?, ?, COALESCE(?, (
                    SELECT version FROM deployments
                    WHERE tenant_id = ? AND service = ? AND deployed_at <= ?
                    ORDER BY deployed_at DESC, id DESC LIMIT 1
                )), ?, ?, ?)
                RETURNING {_COLUMNS}""",
            (
                d.id, tenant_id, d.service, d.version, d.previous_version,
                tenant_id, d.service, d.deployed_at,
                d.environment, d.deployed_at, d.source.value,
            ),
        ) as cur:
            row = await cur.fetchone()
        await db.commit()
        return _deployment(row)

    async def record_new_version(self, db: Any, tenant_id: str, d: Deployment) -> Deployment | None:
        """Insert ``d`` unless a deploy of the service already names this version,
        as the one deployed or the one it replaced (the versions ``versions`` reads).

        For deploys noticed in telemetry: every ingest process notices the same
        change, a version a pipeline already posted is not a second deploy, and
        neither is the version a recorded deploy replaced (a process that started
        mid-rollout seeing the old replicas after the new). Returns None when
        nothing was inserted. The partial unique index settles two processes
        inserting at once.
        """
        async with db.execute(
            f"""INSERT INTO deployments
                  (id, tenant_id, service, version, previous_version, environment, deployed_at, source)
                SELECT ?, ?, ?, ?, ?, ?, ?::timestamptz, ?
                WHERE NOT EXISTS (
                    SELECT 1 FROM deployments
                    WHERE tenant_id = ? AND service = ? AND (version = ? OR previous_version = ?)
                )
                ON CONFLICT (tenant_id, service, version) WHERE source <> 'api' DO NOTHING
                RETURNING {_COLUMNS}""",
            (
                d.id, tenant_id, d.service, d.version, d.previous_version, d.environment,
                d.deployed_at, d.source.value,
                tenant_id, d.service, d.version, d.version,
            ),
        ) as cur:
            row = await cur.fetchone()
        await db.commit()
        return None if row is None else _deployment(row)

    async def attach_noticed(
        self, db: Any, tenant_id: str, d: Deployment, *, within: timedelta,
    ) -> Deployment | None:
        """Make the deploy of ``d``'s version noticed at ingest within ``within`` of
        ``d.deployed_at`` the one ``d`` posts: source 'api', the earlier deployed_at,
        ``d``'s environment if it had none. None when ingest noticed no such deploy.

        The partial unique index keeps one noticed deploy per version.
        """
        async with db.execute(
            f"""UPDATE deployments
                   SET source = ?, deployed_at = LEAST(deployed_at, ?::timestamptz),
                       environment = COALESCE(environment, ?)
                WHERE tenant_id = ? AND service = ? AND version = ? AND source IN (?, ?)
                  AND deployed_at >= ?::timestamptz AND deployed_at <= ?::timestamptz
                RETURNING {_COLUMNS}""",
            (
                DeploymentSource.API.value, d.deployed_at, d.environment,
                tenant_id, d.service, d.version, DeploymentSource.DETECTED.value, DeploymentSource.LOG.value,
                d.deployed_at - within, d.deployed_at + within,
            ),
        ) as cur:
            row = await cur.fetchone()
        await db.commit()
        return None if row is None else _deployment(row)

    async def versions(self, db: Any, tenant_id: str, service: str) -> tuple[str | None, set[str]]:
        """The version of the service's latest deploy, and every version its recent
        deploys name (deployed or replaced). (None, empty) when it has none."""
        async with db.execute(
            """SELECT version, previous_version FROM deployments
               WHERE tenant_id = ? AND service = ?
               ORDER BY deployed_at DESC, id DESC LIMIT ?""",
            (tenant_id, service, VERSION_HISTORY_ROWS),
        ) as cur:
            rows = await cur.fetchall()
        if not rows:
            return None, set()
        known = {r[0] for r in rows} | {r[1] for r in rows if r[1]}
        return rows[0][0], known

    async def list(
        self,
        db: Any,
        tenant_id: str,
        *,
        start: datetime,
        end: datetime,
        service: str | None = None,
        limit: int = 100,
    ) -> list[Deployment]:
        """Deploys with ``start <= deployed_at <= end``, newest first."""
        sql = f"SELECT {_COLUMNS} FROM deployments WHERE tenant_id = ? AND deployed_at >= ? AND deployed_at <= ?"
        params: list[object] = [tenant_id, start, end]
        if service is not None:
            sql += " AND service = ?"
            params.append(service)
        sql += " ORDER BY deployed_at DESC, id DESC LIMIT ?"
        params.append(limit)
        async with db.execute(sql, params) as cur:
            rows = await cur.fetchall()
        return [_deployment(r) for r in rows]
