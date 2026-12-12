"""Add the agent's own target to an SLO proposal whose target the model proposed

Revision ID: 019
Revises: 018
Create Date: 2026-12-12

slo_proposals gains agent_target: for a proposal whose target the model proposed, the target the agent's
own rules give the same operation and type on the data it was made from. The SLO agent's re-check keeps
the model's target until the agent's own on the latest data moves more than 5% from it, or the rules a
new card's target meets would change the model's, rather than replacing it with nothing new in the data. Nullable and additive: the agent's own proposals have none,
and so does every proposal saved before this revision, as nothing recorded what the agent would have
proposed then; those are re-checked as before. An older image ignores it. The storage bootstrap has the
same ADD COLUMN IF NOT EXISTS for a database that doesn't run Alembic.
"""
from collections.abc import Sequence

from alembic import op

revision: str = "019"
down_revision: str | None = "018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE slo_proposals ADD COLUMN IF NOT EXISTS agent_target DOUBLE PRECISION")


def downgrade() -> None:
    op.execute("ALTER TABLE slo_proposals DROP COLUMN IF EXISTS agent_target")
