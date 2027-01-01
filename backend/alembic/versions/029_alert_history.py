"""Keep each change of an alert in one table

Revision ID: 029
Revises: 028
Create Date: 2027-01-01

alert_history holds one row per change of an alert (fired, updated or cleared), with the agent that raised it as
its source, and a row of its own for a notice of that change on one channel. The unique index on (tenant_id,
source, alert_key, change, channel) makes a write idempotent: writing the same change again inserts nothing.
changed_at is when the change happened, which retention reads; recorded_at is when the row was written.

The table is new and empty, so its indexes are built in the same transaction. The storage bootstrap has the same
CREATE TABLE IF NOT EXISTS and CREATE INDEX IF NOT EXISTS for a database that doesn't run Alembic.
"""
from collections.abc import Sequence

from alembic import op

revision: str = "029"
down_revision: str | None = "028"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """CREATE TABLE IF NOT EXISTS alert_history (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    source TEXT NOT NULL,
    alert_key TEXT NOT NULL,
    change TEXT NOT NULL,
    channel TEXT NOT NULL DEFAULT '',
    service TEXT NOT NULL DEFAULT '',
    severity TEXT NOT NULL DEFAULT '',
    details JSONB NOT NULL DEFAULT '{}',
    cycle_id TEXT,
    changed_at TIMESTAMPTZ NOT NULL,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now()
)"""
    )
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_alert_history_change "
        "ON alert_history (tenant_id, source, alert_key, change, channel)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_alert_history_tenant_time ON alert_history (tenant_id, changed_at DESC)"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS alert_history")
