"""Add the SLO an approval request's ask named, which places its rows

Revision ID: 016
Revises: 015
Create Date: 2026-11-16

approvals gains ask_slo_id: the SLO the request's ask named that its params don't, as an ask to lift or
override a freeze names the one the freeze named. The row of each answer to the request, and of its run,
name it too, so an SLO's drill-down lists the whole request where it lists the ask. It only places those
rows, so it isn't in the params an SLO's removal reads. Nullable and additive: a request saved before has
none, and its run reads the SLO itself, as it did. An older image ignores it. The storage bootstrap has the
same ADD COLUMN IF NOT EXISTS for a database that doesn't run Alembic.
"""
from collections.abc import Sequence

from alembic import op

revision: str = "016"
down_revision: str | None = "015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE approvals ADD COLUMN IF NOT EXISTS ask_slo_id TEXT")


def downgrade() -> None:
    op.execute("ALTER TABLE approvals DROP COLUMN IF EXISTS ask_slo_id")
