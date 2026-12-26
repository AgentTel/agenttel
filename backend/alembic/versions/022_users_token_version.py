"""Give each user a token version, so a password change ends the sign-ins made before it

Revision ID: 022
Revises: 021
Create Date: 2026-12-25

users gains token_version, 0 to start. Every login token carries it as "ver", and get_current_user refuses a
token with another. A password change or reset raises it, so the tokens signed before stop working; a token
signed before this revision carries no "ver" and counts as 0. Additive, with a default, and an older image
ignores it. The storage bootstrap has the same ADD COLUMN IF NOT EXISTS for a database that doesn't run Alembic.
"""
from collections.abc import Sequence

from alembic import op

revision: str = "022"
down_revision: str | None = "021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS token_version INTEGER NOT NULL DEFAULT 0")


def downgrade() -> None:
    op.execute("ALTER TABLE users DROP COLUMN IF EXISTS token_version")
