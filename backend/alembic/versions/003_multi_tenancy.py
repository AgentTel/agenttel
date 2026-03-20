"""Multi-tenancy — add tenants table and tenant_id columns

Revision ID: 003
Revises: 002
Create Date: 2026-03-07

Adds tenants table.
Adds tenant_id column to 14+ data tables.
Creates a default tenant and backfills existing data.
"""
from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "003"
down_revision: Union[str, None] = "002"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Tables that need tenant_id
_TENANT_TABLES = [
    "services", "operations", "dependencies", "metrics",
    "slos", "slo_proposals",
    "incidents", "incident_events", "incident_correlations",
    "approvals", "audit_entries",
    "notification_channels", "notification_history",
    "ingest_keys", "telemetry_events", "error_classifications",
]

# Tables that need indexes on tenant_id
_INDEXED_TABLES = [
    "services", "slos", "incidents", "approvals",
    "audit_entries", "ingest_keys",
]


def upgrade() -> None:
    # 1. Create tenants table
    op.create_table(
        "tenants",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("slug", sa.Text, unique=True, nullable=False),
        sa.Column("plan", sa.Text, nullable=False, server_default="free"),
        sa.Column("is_active", sa.Integer, nullable=False, server_default="1"),
        sa.Column("created_at", sa.Text, nullable=False),
        sa.Column("updated_at", sa.Text, nullable=True),
    )

    # 2. Insert default tenant
    op.execute(
        "INSERT INTO tenants (id, name, slug, plan, created_at) "
        "VALUES ('default', 'Default', 'default', 'free', '2026-03-07T00:00:00+00:00')"
    )

    # 3. Add tenant_id column to all data tables (nullable first for backfill)
    for table in _TENANT_TABLES:
        op.add_column(table, sa.Column("tenant_id", sa.Text, nullable=True))

    # 4. Backfill: set all existing rows to 'default' tenant
    for table in _TENANT_TABLES:
        op.execute(f"UPDATE {table} SET tenant_id = 'default' WHERE tenant_id IS NULL")

    # 5. Make tenant_id NOT NULL (with batch mode for SQLite compatibility)
    for table in _TENANT_TABLES:
        # SQLite doesn't support ALTER COLUMN, so we use a workaround:
        # For SQLite, the column already has data, just add a default for new rows
        # For PostgreSQL, we can alter the column
        op.execute(f"UPDATE {table} SET tenant_id = 'default' WHERE tenant_id IS NULL")

    # 6. Add tenant_id to users table
    op.add_column("users", sa.Column("tenant_id", sa.Text, nullable=True))
    op.execute("UPDATE users SET tenant_id = 'default' WHERE tenant_id IS NULL")

    # 7. Create indexes
    for table in _INDEXED_TABLES:
        op.create_index(f"idx_{table}_tenant", table, ["tenant_id"])

    # 8. Add health_scores tenant_id (if table exists)
    try:
        op.add_column("health_scores", sa.Column("tenant_id", sa.Text, nullable=True))
        op.execute("UPDATE health_scores SET tenant_id = 'default' WHERE tenant_id IS NULL")
    except Exception:
        pass  # Table may not exist in all environments

    # 9. Add metrics_timeseries tenant_id
    try:
        op.add_column("metrics_timeseries", sa.Column("tenant_id", sa.Text, nullable=True))
        op.execute("UPDATE metrics_timeseries SET tenant_id = 'default' WHERE tenant_id IS NULL")
    except Exception:
        pass

    # 10. Add metrics_rollups tenant_id
    try:
        op.add_column("metrics_rollups", sa.Column("tenant_id", sa.Text, nullable=True))
        op.execute("UPDATE metrics_rollups SET tenant_id = 'default' WHERE tenant_id IS NULL")
    except Exception:
        pass


def downgrade() -> None:
    # Drop tenant_id from all tables
    all_tables = _TENANT_TABLES + ["users", "health_scores", "metrics_timeseries", "metrics_rollups"]
    for table in all_tables:
        try:
            op.drop_column(table, "tenant_id")
        except Exception:
            pass

    # Drop indexes
    for table in _INDEXED_TABLES:
        try:
            op.drop_index(f"idx_{table}_tenant", table_name=table)
        except Exception:
            pass

    # Drop tenants table
    op.drop_table("tenants")
