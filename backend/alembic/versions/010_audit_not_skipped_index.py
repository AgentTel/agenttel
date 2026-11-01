"""Add a partial index for what agents did, past the actions only recorded

Revision ID: 010
Revises: 009
Create Date: 2026-10-30

audit_logger.list_actions() (the feed, insights, postmortems, toil detection, the ROI figures)
reads the newest rows that aren't outcome skipped. After a long record-only period those newest
rows are all skipped, and the read walked every one of them: 13 ms at 120,000 rows, 60 ms at
300,000, 105 ms at 600,000, 200 to 310 ms and 65,000 blocks read at a million. With this index,
0.1 ms at every size. It holds only the rows that aren't skipped, so recording pays nothing.

Built CONCURRENTLY so writes carry on, which needs its own transaction. Additive: nothing else
changes. The storage bootstrap has the same CREATE INDEX IF NOT EXISTS for a database that
doesn't run Alembic.
"""
from collections.abc import Sequence

from alembic import op

revision: str = "010"
down_revision: str | None = "009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_audit_tenant_time_not_skipped "
            "ON audit_entries (tenant_id, timestamp DESC, id DESC) "
            "WHERE outcome IS NULL OR outcome <> 'skipped'"
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_audit_tenant_time_not_skipped")
