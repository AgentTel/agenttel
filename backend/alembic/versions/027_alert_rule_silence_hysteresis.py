"""Give alert rules an end to their silence, a for-duration and a clear threshold

Revision ID: 027
Revises: 024
Create Date: 2026-12-24

alert_rules gains three columns:
- silenced_until: when a silence ends (ISO 8601, UTC). NULL with silenced_at set is a silence with no end;
  NULL with no silenced_at is no silence.
- for_minutes: how long the rule's condition must hold before it fires. 0, the default, fires on the first
  window that breaches, as every rule saved before did.
- clear_threshold: the value the rule must get back past before a firing rule clears, so a value that hovers
  at the threshold doesn't fire and clear over and over. NULL clears at the threshold itself.

Additive: rows saved before read as no end to their silence, 0 minutes and no clear threshold, and an older
image ignores the columns. The storage bootstrap has the same ADD COLUMN IF NOT EXISTS for a database that
doesn't run Alembic.
"""
from collections.abc import Sequence

from alembic import op

revision: str = "027"
down_revision: str | None = "024"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE alert_rules ADD COLUMN IF NOT EXISTS silenced_until TEXT")
    op.execute("ALTER TABLE alert_rules ADD COLUMN IF NOT EXISTS for_minutes INTEGER NOT NULL DEFAULT 0")
    op.execute("ALTER TABLE alert_rules ADD COLUMN IF NOT EXISTS clear_threshold DOUBLE PRECISION")


def downgrade() -> None:
    op.execute("ALTER TABLE alert_rules DROP COLUMN IF EXISTS clear_threshold")
    op.execute("ALTER TABLE alert_rules DROP COLUMN IF EXISTS for_minutes")
    op.execute("ALTER TABLE alert_rules DROP COLUMN IF EXISTS silenced_until")
