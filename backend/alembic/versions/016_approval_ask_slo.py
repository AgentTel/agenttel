"""Add the SLO an approval request's ask named, which places its rows, and the freeze it was about

Revision ID: 016
Revises: 015
Create Date: 2026-11-16

approvals gains ask_slo_id: the SLO the request's ask named that its params don't, as an ask to lift or
override a freeze names the one the freeze named. The row of each answer to the request, and of its run,
name it too, so an SLO's drill-down lists the whole request where it lists the ask. It only places those
rows, so it isn't in the params an SLO's removal reads. And ask_freeze_id, read with it: the freeze a
person's override or lift through a tool was asked about, so approving it lifts that freeze or nothing,
never one that began since. Both nullable and additive: a request saved before has neither, and its run
reads the SLO itself and lifts whatever freeze is on, as it did. An older image ignores them. The storage
bootstrap has the same ADD COLUMN IF NOT EXISTS for a database that doesn't run Alembic.
"""
from collections.abc import Sequence

from alembic import op

revision: str = "016"
down_revision: str | None = "015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE approvals ADD COLUMN IF NOT EXISTS ask_slo_id TEXT")
    op.execute("ALTER TABLE approvals ADD COLUMN IF NOT EXISTS ask_freeze_id TEXT")


def downgrade() -> None:
    op.execute("ALTER TABLE approvals DROP COLUMN IF EXISTS ask_freeze_id")
    op.execute("ALTER TABLE approvals DROP COLUMN IF EXISTS ask_slo_id")
