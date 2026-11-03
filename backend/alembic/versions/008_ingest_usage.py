"""Add ingest_usage table for durable per-tenant ingestion counters

Revision ID: 008
Revises: 007
Create Date: 2026-04-15

Durable backup for the volatile Redis per-tenant usage counters.
Counters are aggregated per tenant per signal
type (spans/metrics/logs) per calendar day.  Increments use UPSERT
to keep write volume low relative to per-event rows.
"""
from collections.abc import Sequence

from alembic import op

revision: str = "008"
down_revision: str | None = "007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS ingest_usage (
            tenant_id   TEXT NOT NULL,
            signal_type TEXT NOT NULL,
            day         TEXT NOT NULL,
            count       BIGINT NOT NULL DEFAULT 0,
            updated_at  TEXT NOT NULL,
            PRIMARY KEY (tenant_id, signal_type, day)
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS idx_ingest_usage_tenant_day ON ingest_usage(tenant_id, day)")
    op.execute("CREATE INDEX IF NOT EXISTS idx_ingest_usage_day ON ingest_usage(day)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS ingest_usage")
