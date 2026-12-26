"""Keep when an SLO's burn alert last cleared, on its budget

Revision ID: 023
Revises: 022
Create Date: 2026-12-26

slo_budgets gains alert_cleared_at: when a burn alert last stopped firing on the SLO, so an answer that
holds deploys on a spent budget can say the alert is over. NULL while one fires, before any has, and on a
budget saved before, until an alert next clears. Nullable and additive, and an older image ignores it. The
storage bootstrap has the same ADD COLUMN IF NOT EXISTS for a database that doesn't run Alembic.
"""
from collections.abc import Sequence

from alembic import op

revision: str = "023"
down_revision: str | None = "022"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE slo_budgets ADD COLUMN IF NOT EXISTS alert_cleared_at TEXT")


def downgrade() -> None:
    op.execute("ALTER TABLE slo_budgets DROP COLUMN IF EXISTS alert_cleared_at")
