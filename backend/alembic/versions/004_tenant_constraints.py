"""Add tenant-aware unique constraints and missing tenant_id indexes

Revision ID: 004
Revises: 003
Create Date: 2026-03-08

Adds UNIQUE indexes on (tenant_id, natural-key) columns so that two
tenants can have the same service/operation/dependency/metric names
without colliding.

Adds missing single-column tenant_id indexes on 12 tables that
previously required full table scans for tenant-filtered queries.
"""
from typing import Sequence, Union

from alembic import op

revision: str = "004"
down_revision: Union[str, None] = "003"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Tenant-aware unique constraints
_UNIQUE_INDEXES = [
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_services_tenant_name ON services(tenant_id, name)",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_operations_tenant ON operations(tenant_id, service_name, name)",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_dependencies_tenant ON dependencies(tenant_id, source, target)",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_metrics_tenant ON metrics(tenant_id, service_name, operation_name, metric_name)",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_metrics_rollups_tenant ON metrics_rollups(tenant_id, service_name, operation_name, metric_name, resolution, bucket_start)",
]

# Missing tenant_id indexes
_TENANT_INDEXES = [
    "CREATE INDEX IF NOT EXISTS idx_operations_tenant ON operations(tenant_id)",
    "CREATE INDEX IF NOT EXISTS idx_dependencies_tenant ON dependencies(tenant_id)",
    "CREATE INDEX IF NOT EXISTS idx_metrics_tenant ON metrics(tenant_id)",
    "CREATE INDEX IF NOT EXISTS idx_approvals_tenant ON approvals(tenant_id)",
    "CREATE INDEX IF NOT EXISTS idx_audit_tenant ON audit_entries(tenant_id)",
    "CREATE INDEX IF NOT EXISTS idx_notif_channels_tenant ON notification_channels(tenant_id)",
    "CREATE INDEX IF NOT EXISTS idx_notif_history_tenant ON notification_history(tenant_id)",
    "CREATE INDEX IF NOT EXISTS idx_metrics_ts_tenant ON metrics_timeseries(tenant_id)",
    "CREATE INDEX IF NOT EXISTS idx_rollups_tenant ON metrics_rollups(tenant_id)",
    "CREATE INDEX IF NOT EXISTS idx_health_tenant ON health_scores(tenant_id)",
    "CREATE INDEX IF NOT EXISTS idx_telemetry_tenant ON telemetry_events(tenant_id)",
    "CREATE INDEX IF NOT EXISTS idx_errors_tenant ON error_classifications(tenant_id)",
]


def upgrade() -> None:
    # Tenant-aware unique constraints
    for stmt in _UNIQUE_INDEXES:
        op.execute(stmt)

    # Missing tenant_id indexes
    for stmt in _TENANT_INDEXES:
        op.execute(stmt)


def downgrade() -> None:
    # Drop unique indexes
    op.execute("DROP INDEX IF EXISTS uq_services_tenant_name")
    op.execute("DROP INDEX IF EXISTS uq_operations_tenant")
    op.execute("DROP INDEX IF EXISTS uq_dependencies_tenant")
    op.execute("DROP INDEX IF EXISTS uq_metrics_tenant")
    op.execute("DROP INDEX IF EXISTS uq_metrics_rollups_tenant")

    # Drop tenant_id indexes
    op.execute("DROP INDEX IF EXISTS idx_operations_tenant")
    op.execute("DROP INDEX IF EXISTS idx_dependencies_tenant")
    op.execute("DROP INDEX IF EXISTS idx_metrics_tenant")
    op.execute("DROP INDEX IF EXISTS idx_approvals_tenant")
    op.execute("DROP INDEX IF EXISTS idx_audit_tenant")
    op.execute("DROP INDEX IF EXISTS idx_notif_channels_tenant")
    op.execute("DROP INDEX IF EXISTS idx_notif_history_tenant")
    op.execute("DROP INDEX IF EXISTS idx_metrics_ts_tenant")
    op.execute("DROP INDEX IF EXISTS idx_rollups_tenant")
    op.execute("DROP INDEX IF EXISTS idx_health_tenant")
    op.execute("DROP INDEX IF EXISTS idx_telemetry_tenant")
    op.execute("DROP INDEX IF EXISTS idx_errors_tenant")
