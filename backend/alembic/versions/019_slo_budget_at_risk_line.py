"""Keep the line an SLO's status turned at_risk at, on its budget

Revision ID: 019
Revises: 018
Create Date: 2026-12-12

slo_budgets gains at_risk_line: the budget left at or under which the status reads at_risk, the Error
Budget agent's yellow line for the SLO's service when the budget was measured (25% by default, a
service's own where it has one), so the SLO page names the line its status went by. Nullable and
additive: a budget saved before reads as the default line until its next measurement, within a run of
the SLO agent, and an older image ignores it. The storage bootstrap has the same ADD COLUMN IF NOT
EXISTS for a database that doesn't run Alembic.
"""
from collections.abc import Sequence

from alembic import op

revision: str = "019"
down_revision: str | None = "018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE slo_budgets ADD COLUMN IF NOT EXISTS at_risk_line DOUBLE PRECISION")


def downgrade() -> None:
    op.execute("ALTER TABLE slo_budgets DROP COLUMN IF EXISTS at_risk_line")
