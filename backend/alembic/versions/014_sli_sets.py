"""Which set an SLO's SLI counted, on its budget and on a freeze resting on it (#353)

Revision ID: 014
Revises: 013
Create Date: 2026-11-03

slo_budgets gains sli_set ('served': what the key serves, as it had a SERVER, CONSUMER or unknown-kind
span in the lookback; 'all': every span), entry_lookback_days (how far back the store looked), and
served_none_last_hour. deploy_freezes gains sli_sets, which set each SLO of the service counted when the
Error Budget agent raised it, as JSON. All empty until written: a budget fills them at its next
measurement, within a run of the SLO agent, and a freeze or budget without them was measured over every
span. Additive: an older image ignores them. The storage bootstrap has the same ALTER TABLEs for a
database that doesn't run Alembic. deploy_freezes comes from the bootstrap, not a migration, so it's
altered only if it's there: on a database Alembic upgrades before the backend first starts, the
bootstrap creates it and adds the column.
"""
from collections.abc import Sequence

from alembic import op

revision: str = "014"
down_revision: str | None = "013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE slo_budgets ADD COLUMN IF NOT EXISTS sli_set TEXT")
    op.execute("ALTER TABLE slo_budgets ADD COLUMN IF NOT EXISTS entry_lookback_days INTEGER")
    op.execute("ALTER TABLE slo_budgets ADD COLUMN IF NOT EXISTS served_none_last_hour BOOLEAN NOT NULL DEFAULT FALSE")
    op.execute("ALTER TABLE IF EXISTS deploy_freezes ADD COLUMN IF NOT EXISTS sli_sets TEXT")


def downgrade() -> None:
    op.execute("ALTER TABLE IF EXISTS deploy_freezes DROP COLUMN IF EXISTS sli_sets")
    op.execute("ALTER TABLE slo_budgets DROP COLUMN IF EXISTS served_none_last_hour")
    op.execute("ALTER TABLE slo_budgets DROP COLUMN IF EXISTS entry_lookback_days")
    op.execute("ALTER TABLE slo_budgets DROP COLUMN IF EXISTS sli_set")
