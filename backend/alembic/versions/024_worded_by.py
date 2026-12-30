"""Say who wrote a card's words

Revision ID: 024
Revises: 023
Create Date: 2026-12-26

approvals and slo_proposals gain worded_by: who wrote what a person reads on the card, 'rules' (the agent's own
code) or 'model' (the configured LLM, from what the rules decided; models/explanation.py). NULL: not said, as for
every row from before.

Additive and nullable, and an older image ignores it. The storage bootstrap has the same ADD COLUMN IF NOT EXISTS
for a database that doesn't run Alembic.
"""
from collections.abc import Sequence

from alembic import op

revision: str = "024"
down_revision: str | None = "023"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("approvals", "slo_proposals")


def upgrade() -> None:
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS worded_by TEXT")


def downgrade() -> None:
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS worded_by")
