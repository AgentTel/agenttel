"""Add updated_at + convert created_at to TIMESTAMPTZ on slos and slo_proposals

Revision ID: 009
Revises: 008
Create Date: 2026-05-13

Issue #63. Two changes per table:

1. Add ``updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()``. Existing rows are
   backfilled with their ``created_at`` value so they get a semantically
   correct initial value (not all-NOW() as of migration day).
2. Convert ``created_at`` from TEXT to TIMESTAMPTZ for internal consistency
   within these two tables. All 488 existing rows (241 SLOs + 247 proposals
   at time of writing) are ISO-8601 UTC strings and cast cleanly.

Each step is split out (ADD nullable → backfill → SET NOT NULL → SET DEFAULT)
to avoid PostgreSQL's table-rewrite path that ``NOT NULL DEFAULT NOW()`` in a
single ALTER would trigger (NOW() is non-immutable, so PG can't elide).
"""
from collections.abc import Sequence

from alembic import op

revision: str = "009"
down_revision: str | None = "008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # ---- slos -----------------------------------------------------------
    # 1. updated_at column: 4-step add + backfill to avoid table rewrite
    op.execute("ALTER TABLE slos ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ")
    op.execute("UPDATE slos SET updated_at = created_at::timestamptz WHERE updated_at IS NULL")
    op.execute("ALTER TABLE slos ALTER COLUMN updated_at SET NOT NULL")
    op.execute("ALTER TABLE slos ALTER COLUMN updated_at SET DEFAULT NOW()")

    # 2. Convert created_at TEXT → TIMESTAMPTZ in place
    op.execute(
        "ALTER TABLE slos ALTER COLUMN created_at TYPE TIMESTAMPTZ "
        "USING created_at::timestamptz"
    )
    op.execute("ALTER TABLE slos ALTER COLUMN created_at SET DEFAULT NOW()")

    # ---- slo_proposals --------------------------------------------------
    op.execute("ALTER TABLE slo_proposals ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ")
    op.execute("UPDATE slo_proposals SET updated_at = created_at::timestamptz WHERE updated_at IS NULL")
    op.execute("ALTER TABLE slo_proposals ALTER COLUMN updated_at SET NOT NULL")
    op.execute("ALTER TABLE slo_proposals ALTER COLUMN updated_at SET DEFAULT NOW()")

    op.execute(
        "ALTER TABLE slo_proposals ALTER COLUMN created_at TYPE TIMESTAMPTZ "
        "USING created_at::timestamptz"
    )
    op.execute("ALTER TABLE slo_proposals ALTER COLUMN created_at SET DEFAULT NOW()")


def downgrade() -> None:
    # Revert created_at back to TEXT (ISO-8601 string), then drop updated_at.
    op.execute(
        "ALTER TABLE slo_proposals ALTER COLUMN created_at DROP DEFAULT"
    )
    op.execute(
        "ALTER TABLE slo_proposals ALTER COLUMN created_at TYPE TEXT "
        "USING to_char(created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US+00:00')"
    )
    op.execute("ALTER TABLE slo_proposals DROP COLUMN IF EXISTS updated_at")

    op.execute("ALTER TABLE slos ALTER COLUMN created_at DROP DEFAULT")
    op.execute(
        "ALTER TABLE slos ALTER COLUMN created_at TYPE TEXT "
        "USING to_char(created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US+00:00')"
    )
    op.execute("ALTER TABLE slos DROP COLUMN IF EXISTS updated_at")
