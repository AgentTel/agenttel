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

The build holds the store's lock on its index builds (postgres.SLI_INDEX_LOCK_KEY), as the store's own do.
A process starting while it runs finds the lock taken and looks again later, rather than find the index
invalid while it's being built and build all of it a second time. The lock is tried, never waited on in a
statement, so nothing here holds a snapshot that a build of the store's would wait for. A build cut short
(a timeout, a Ctrl-C) leaves an invalid index, which IF NOT EXISTS would keep and the next run would stamp:
it's rebuilt here instead. `alembic upgrade --sql` can't look at the database, so it prints the CREATE alone.
"""
import logging
import time
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import context, op

revision: str = "015"
down_revision: str | None = "014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")

_INDEX = (
    "idx_spans_errors ON spans (tenant_id, service_name, operation_name, recorded_at) "
    "WHERE COALESCE(is_error, status_code = 2)"
)
# postgres.SLI_INDEX_LOCK_KEY: one builder of the spans indexes at a time, this migration or the store.
_LOCK_KEY = 7264803
_LOCK_RETRY_SECONDS = 1.0


def upgrade() -> None:
    if context.is_offline_mode():
        with op.get_context().autocommit_block():
            op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_INDEX}")
        return
    bind = op.get_bind()
    columns = bind.execute(sa.text(
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'spans' "
        "AND (column_name = 'is_error' OR (column_name = 'status_code' AND data_type = 'integer'))"
    )).scalar()
    if columns != 2:
        return
    with op.get_context().autocommit_block():
        while not bind.execute(sa.text(f"SELECT pg_try_advisory_lock({_LOCK_KEY})")).scalar():
            logger.info("Waiting for the telemetry store's build of the spans indexes to finish")
            time.sleep(_LOCK_RETRY_SECONDS)
        try:
            op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_INDEX}")
            valid = bind.execute(sa.text(
                "SELECT i.indisvalid FROM pg_class c JOIN pg_index i ON i.indexrelid = c.oid "
                "WHERE c.relname = 'idx_spans_errors'"
            )).scalar()
            if valid is False:
                logger.info("Rebuilding idx_spans_errors, left invalid by an earlier build")
                op.execute("REINDEX INDEX CONCURRENTLY idx_spans_errors")
        finally:
            bind.execute(sa.text(f"SELECT pg_advisory_unlock({_LOCK_KEY})"))


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_spans_errors")
