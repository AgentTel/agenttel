"""Add slos.latency_objective: the share of a latency SLO's requests to be under its target

Revision ID: 011
Revises: 010
Create Date: 2026-11-01

Existing rows get 99%, which with their target as the threshold keeps the old pass/fail line.
A constant default needs no table rewrite. Additive: an older image ignores the column. The
storage bootstrap has the same ALTER TABLE for a database that doesn't run Alembic.
"""
from collections.abc import Sequence

from alembic import op

revision: str = "011"
down_revision: str | None = "010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE slos ADD COLUMN IF NOT EXISTS latency_objective DOUBLE PRECISION NOT NULL DEFAULT 0.99")


def downgrade() -> None:
    op.execute("ALTER TABLE slos DROP COLUMN IF EXISTS latency_objective")
