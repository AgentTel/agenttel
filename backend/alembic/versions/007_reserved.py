"""Reserved revision (no schema changes).

Revision ID: 007
Revises: 006
Create Date: 2026-03-18

Kept so the revision chain 006 → 007 → 008 stays intact. The tables it used to
create belong to an optional plugin, which creates them itself at startup.
"""
from collections.abc import Sequence

revision: str = "007"
down_revision: str | None = "006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
