"""An SLO budget's counts, and a proposal's objective and observed share

Revision ID: 013
Revises: 012
Create Date: 2026-11-01

slo_budgets gains bad, total and allowed_bad: the budget as counts. Empty until the next
measurement, which is within a run of the SLO agent. slo_proposals gains latency_objective, and
the share of requests under the proposed threshold over the window it was read from. Additive: an
older image ignores all of them. slo_budgets.p99_at stays, unused. The storage bootstrap has the
same ALTER TABLEs for a database that doesn't run Alembic.
"""
from collections.abc import Sequence

from alembic import op

revision: str = "013"
down_revision: str | None = "012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE slo_budgets ADD COLUMN IF NOT EXISTS bad DOUBLE PRECISION")
    op.execute("ALTER TABLE slo_budgets ADD COLUMN IF NOT EXISTS total DOUBLE PRECISION")
    op.execute("ALTER TABLE slo_budgets ADD COLUMN IF NOT EXISTS allowed_bad DOUBLE PRECISION")
    op.execute("ALTER TABLE slo_proposals ADD COLUMN IF NOT EXISTS latency_objective DOUBLE PRECISION NOT NULL DEFAULT 0.99")
    op.execute("ALTER TABLE slo_proposals ADD COLUMN IF NOT EXISTS observed_share DOUBLE PRECISION")
    op.execute("ALTER TABLE slo_proposals ADD COLUMN IF NOT EXISTS observed_share_from TIMESTAMPTZ")
    op.execute("ALTER TABLE slo_proposals ADD COLUMN IF NOT EXISTS observed_share_days INTEGER")


def downgrade() -> None:
    op.execute("ALTER TABLE slo_proposals DROP COLUMN IF EXISTS observed_share_days")
    op.execute("ALTER TABLE slo_proposals DROP COLUMN IF EXISTS observed_share_from")
    op.execute("ALTER TABLE slo_proposals DROP COLUMN IF EXISTS observed_share")
    op.execute("ALTER TABLE slo_proposals DROP COLUMN IF EXISTS latency_objective")
    op.execute("ALTER TABLE slo_budgets DROP COLUMN IF EXISTS allowed_bad")
    op.execute("ALTER TABLE slo_budgets DROP COLUMN IF EXISTS total")
    op.execute("ALTER TABLE slo_budgets DROP COLUMN IF EXISTS bad")
