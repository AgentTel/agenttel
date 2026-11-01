"""Add removal to slos, and why a waiting approval or proposal closed

Revision ID: 012
Revises: 010
Create Date: 2026-11-01

Remove SLO keeps the row and its history: removed_at and removed_by mark it, and reads leave it
out. closed_reason says why an approval or a proposal closed without anyone deciding on it
(status expired, "SLO removed"). All nullable and additive; the storage bootstrap has the same
ADD COLUMN IF NOT EXISTS for a database that doesn't run Alembic.

Number 011 is taken by the SLO latency foundation, which isn't on main yet: when it lands first,
this revises 011 instead of 010.
"""
from collections.abc import Sequence

from alembic import op

revision: str = "012"
down_revision: str | None = "010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE slos ADD COLUMN IF NOT EXISTS removed_at TIMESTAMPTZ")
    op.execute("ALTER TABLE slos ADD COLUMN IF NOT EXISTS removed_by TEXT")
    op.execute("ALTER TABLE approvals ADD COLUMN IF NOT EXISTS closed_reason TEXT")
    op.execute("ALTER TABLE slo_proposals ADD COLUMN IF NOT EXISTS closed_reason TEXT")


def downgrade() -> None:
    op.execute("ALTER TABLE slo_proposals DROP COLUMN IF EXISTS closed_reason")
    op.execute("ALTER TABLE approvals DROP COLUMN IF EXISTS closed_reason")
    op.execute("ALTER TABLE slos DROP COLUMN IF EXISTS removed_by")
    op.execute("ALTER TABLE slos DROP COLUMN IF EXISTS removed_at")
