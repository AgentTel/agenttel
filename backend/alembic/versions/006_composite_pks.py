"""Composite primary keys for tenant-scoped tables

Revision ID: 006
Revises: 005
Create Date: 2026-03-12

Change services, operations, and dependencies tables to
use composite primary keys that include tenant_id, enabling multiple tenants
to have services with the same name.
"""
from collections.abc import Sequence

from alembic import op

revision: str = "006"
down_revision: str | None = "005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Recreate tables with composite primary keys.

    SQLite requires batch_alter_table (table recreation) to change PKs.
    PostgreSQL uses ALTER TABLE ... DROP/ADD CONSTRAINT.
    """
    bind = op.get_bind()
    dialect = bind.dialect.name

    if dialect == "sqlite":
        _upgrade_sqlite()
    else:
        _upgrade_postgres()


def _upgrade_sqlite() -> None:
    """SQLite: use batch_alter_table to recreate tables with new PKs."""
    # Services: name TEXT PRIMARY KEY → PRIMARY KEY (tenant_id, name)
    with op.batch_alter_table("services", recreate="always") as batch_op:
        batch_op.drop_constraint("pk_services", type_="primary")  # type: ignore[arg-type]
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS services_new (
            name TEXT NOT NULL,
            tenant_id TEXT NOT NULL DEFAULT 'default',
            tier TEXT NOT NULL DEFAULT 'standard',
            first_seen TEXT,
            last_seen TEXT,
            metadata TEXT NOT NULL DEFAULT '{}',
            team TEXT,
            domain TEXT,
            PRIMARY KEY (tenant_id, name)
        )
        """
    )
    op.execute(
        "INSERT OR IGNORE INTO services_new SELECT name, tenant_id, tier, first_seen, last_seen, metadata, team, domain FROM services"
    )
    op.execute("DROP TABLE services")
    op.execute("ALTER TABLE services_new RENAME TO services")

    # Operations: PRIMARY KEY (service_name, name) → PRIMARY KEY (tenant_id, service_name, name)
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS operations_new (
            service_name TEXT NOT NULL,
            tenant_id TEXT NOT NULL DEFAULT 'default',
            name TEXT NOT NULL,
            latency_p50_ms REAL NOT NULL DEFAULT 0,
            latency_p99_ms REAL NOT NULL DEFAULT 0,
            error_rate REAL NOT NULL DEFAULT 0,
            throughput_rpm REAL NOT NULL DEFAULT 0,
            last_seen TEXT,
            retryable INTEGER NOT NULL DEFAULT 0,
            idempotent INTEGER NOT NULL DEFAULT 0,
            fallback_available INTEGER NOT NULL DEFAULT 0,
            escalation_level TEXT NOT NULL DEFAULT 'standard',
            runbook_url TEXT,
            PRIMARY KEY (tenant_id, service_name, name)
        )
        """
    )
    op.execute(
        "INSERT OR IGNORE INTO operations_new SELECT service_name, tenant_id, name, latency_p50_ms, latency_p99_ms, error_rate, throughput_rpm, last_seen, retryable, idempotent, fallback_available, escalation_level, runbook_url FROM operations"
    )
    op.execute("DROP TABLE operations")
    op.execute("ALTER TABLE operations_new RENAME TO operations")

    # Dependencies: PRIMARY KEY (source, target) → PRIMARY KEY (tenant_id, source, target)
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS dependencies_new (
            source TEXT NOT NULL,
            tenant_id TEXT NOT NULL DEFAULT 'default',
            target TEXT NOT NULL,
            operation TEXT,
            avg_latency_ms REAL NOT NULL DEFAULT 0,
            error_rate REAL NOT NULL DEFAULT 0,
            PRIMARY KEY (tenant_id, source, target)
        )
        """
    )
    op.execute(
        "INSERT OR IGNORE INTO dependencies_new SELECT source, tenant_id, target, operation, avg_latency_ms, error_rate FROM dependencies"
    )
    op.execute("DROP TABLE dependencies")
    op.execute("ALTER TABLE dependencies_new RENAME TO dependencies")

    # Recreate tenant-aware indexes
    op.execute("CREATE INDEX IF NOT EXISTS idx_services_tenant ON services(tenant_id)")
    op.execute("CREATE INDEX IF NOT EXISTS idx_operations_tenant ON operations(tenant_id)")
    op.execute("CREATE INDEX IF NOT EXISTS idx_dependencies_tenant ON dependencies(tenant_id)")


def _upgrade_postgres() -> None:
    """PostgreSQL: ALTER TABLE to change primary keys."""
    # Services
    op.execute("ALTER TABLE services DROP CONSTRAINT IF EXISTS services_pkey")
    op.execute("ALTER TABLE services ADD PRIMARY KEY (tenant_id, name)")

    # Operations
    op.execute("ALTER TABLE operations DROP CONSTRAINT IF EXISTS operations_pkey")
    op.execute("ALTER TABLE operations ADD PRIMARY KEY (tenant_id, service_name, name)")

    # Dependencies
    op.execute("ALTER TABLE dependencies DROP CONSTRAINT IF EXISTS dependencies_pkey")
    op.execute("ALTER TABLE dependencies ADD PRIMARY KEY (tenant_id, source, target)")


def downgrade() -> None:
    """Restore original single-column primary keys."""
    bind = op.get_bind()
    dialect = bind.dialect.name

    if dialect == "sqlite":
        _downgrade_sqlite()
    else:
        _downgrade_postgres()


def _downgrade_sqlite() -> None:
    # Recreate services with original PK
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS services_old (
            name TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL DEFAULT 'default',
            tier TEXT NOT NULL DEFAULT 'standard',
            first_seen TEXT,
            last_seen TEXT,
            metadata TEXT NOT NULL DEFAULT '{}',
            team TEXT,
            domain TEXT
        )
        """
    )
    op.execute(
        "INSERT OR IGNORE INTO services_old SELECT name, tenant_id, tier, first_seen, last_seen, metadata, team, domain FROM services"
    )
    op.execute("DROP TABLE services")
    op.execute("ALTER TABLE services_old RENAME TO services")

    # Operations
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS operations_old (
            service_name TEXT NOT NULL,
            tenant_id TEXT NOT NULL DEFAULT 'default',
            name TEXT NOT NULL,
            latency_p50_ms REAL NOT NULL DEFAULT 0,
            latency_p99_ms REAL NOT NULL DEFAULT 0,
            error_rate REAL NOT NULL DEFAULT 0,
            throughput_rpm REAL NOT NULL DEFAULT 0,
            last_seen TEXT,
            retryable INTEGER NOT NULL DEFAULT 0,
            idempotent INTEGER NOT NULL DEFAULT 0,
            fallback_available INTEGER NOT NULL DEFAULT 0,
            escalation_level TEXT NOT NULL DEFAULT 'standard',
            runbook_url TEXT,
            PRIMARY KEY (service_name, name),
            FOREIGN KEY (service_name) REFERENCES services(name)
        )
        """
    )
    op.execute(
        "INSERT OR IGNORE INTO operations_old SELECT service_name, tenant_id, name, latency_p50_ms, latency_p99_ms, error_rate, throughput_rpm, last_seen, retryable, idempotent, fallback_available, escalation_level, runbook_url FROM operations"
    )
    op.execute("DROP TABLE operations")
    op.execute("ALTER TABLE operations_old RENAME TO operations")

    # Dependencies
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS dependencies_old (
            source TEXT NOT NULL,
            tenant_id TEXT NOT NULL DEFAULT 'default',
            target TEXT NOT NULL,
            operation TEXT,
            avg_latency_ms REAL NOT NULL DEFAULT 0,
            error_rate REAL NOT NULL DEFAULT 0,
            PRIMARY KEY (source, target),
            FOREIGN KEY (source) REFERENCES services(name)
        )
        """
    )
    op.execute(
        "INSERT OR IGNORE INTO dependencies_old SELECT source, tenant_id, target, operation, avg_latency_ms, error_rate FROM dependencies"
    )
    op.execute("DROP TABLE dependencies")
    op.execute("ALTER TABLE dependencies_old RENAME TO dependencies")


def _downgrade_postgres() -> None:
    op.execute("ALTER TABLE services DROP CONSTRAINT IF EXISTS services_pkey")
    op.execute("ALTER TABLE services ADD PRIMARY KEY (name)")

    op.execute("ALTER TABLE operations DROP CONSTRAINT IF EXISTS operations_pkey")
    op.execute("ALTER TABLE operations ADD PRIMARY KEY (service_name, name)")

    op.execute("ALTER TABLE dependencies DROP CONSTRAINT IF EXISTS dependencies_pkey")
    op.execute("ALTER TABLE dependencies ADD PRIMARY KEY (source, target)")
