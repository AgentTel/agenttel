"""Join one agent cycle's rows

Revision ID: 028
Revises: 027
Create Date: 2026-12-26

audit_entries, approvals and llm_usage gain cycle_id: the agent cycle that wrote the row (platform/agent_cycle.py),
also the trace's agenttel.cycle.id. An approved request's run carries the cycle that asked. NULL for a row no cycle
wrote and for rows from before. Each has a partial index on (tenant_id, cycle_id) holding only rows with one, built
CONCURRENTLY so writes carry on (each needs its own transaction).

Additive and nullable, and an older image ignores it. The storage bootstrap has the same ADD COLUMN IF NOT EXISTS and
CREATE INDEX IF NOT EXISTS for a database that doesn't run Alembic. Numbered by the migration ledger; down_revision
is main's head when it merges.
"""
from collections.abc import Sequence

from alembic import op

revision: str = "028"
down_revision: str | None = "027"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("audit_entries", "approvals", "llm_usage")


def upgrade() -> None:
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS cycle_id TEXT")
    with op.get_context().autocommit_block():
        for table in TABLES:
            op.execute(
                f"CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_{table}_cycle "
                f"ON {table} (tenant_id, cycle_id) WHERE cycle_id IS NOT NULL"
            )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for table in TABLES:
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS idx_{table}_cycle")
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS cycle_id")
