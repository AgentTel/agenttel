"""Add a partial index of the failed spans, for an operation's newest failures

Revision ID: 015
Revises: 014
Create Date: 2026-11-14

A chart's drill-down lists a bucket's failed requests newest first: one operation's errors over a range.
Off idx_spans_sli that walks back through every request of the operation from the range's end until it has
found enough failures, a hundred requests read for each failure listed at a 1% error rate. This index holds
only the failed spans, keyed as idx_spans_sli is, so the walk reads failures alone, and only failed spans
cost a write. Its condition is the telemetry store's, word for word, or the planner can't use it.

Built CONCURRENTLY so writes carry on, which needs its own transaction. Additive: the indexes already on
spans stay as they are. The telemetry store builds the same index in the background on a database that
doesn't run Alembic (postgres._SLI_INDEXES): whichever comes first builds it, and the other finds it there.
It's built here only on a spans table the store writes, with its is_error column and a numeric status_code;
on another the store builds it once the storage bootstrap has made the table so.
"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "015"
down_revision: str | None = "014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEX = (
    "idx_spans_errors ON spans (tenant_id, service_name, operation_name, recorded_at) "
    "WHERE COALESCE(is_error, status_code = 2)"
)


def upgrade() -> None:
    columns = op.get_bind().execute(sa.text(
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'spans' "
        "AND (column_name = 'is_error' OR (column_name = 'status_code' AND data_type = 'integer'))"
    )).scalar()
    if columns != 2:
        return
    with op.get_context().autocommit_block():
        op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_INDEX}")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_spans_errors")
