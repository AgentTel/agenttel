"""One email per user, ignoring capitals: a unique index on lower(email)

Revision ID: 015
Revises: 014
Create Date: 2026-11-14

Sign-in takes an email as well as a username and looks the email up ignoring capitals, so two users
with one email under different capitals would leave it refusing both. The unique index keeps that
from happening and serves the lookup. A database that already has such a pair can't take it: it
gets a plain index on lower(email) instead, that email signs in neither, and every user made from
then on is checked as it is made. Not built CONCURRENTLY: users is small, and the brief lock holds
up only writes to users, never a sign-in, which only reads. The storage bootstrap runs the same block
(USERS_EMAIL_INDEX) for a database that doesn't run Alembic, and for one where users comes from
the bootstrap, which this leaves alone until it exists.
"""
from collections.abc import Sequence

from alembic import op

revision: str = "015"
down_revision: str | None = "014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# The same as agenttel_server.platform.storage.postgres.USERS_EMAIL_INDEX (a test holds them equal).
USERS_EMAIL_INDEX = """
DO $$
BEGIN
    IF to_regclass('users') IS NOT NULL AND to_regclass('uq_users_email_lower') IS NULL THEN
        IF EXISTS (SELECT 1 FROM users GROUP BY lower(email) HAVING count(*) > 1) THEN
            CREATE INDEX IF NOT EXISTS idx_users_email_lower ON users (lower(email));
        ELSE
            CREATE UNIQUE INDEX IF NOT EXISTS uq_users_email_lower ON users (lower(email));
        END IF;
    END IF;
END $$;
"""


def upgrade() -> None:
    op.execute(USERS_EMAIL_INDEX)


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_users_email_lower")
    op.execute("DROP INDEX IF EXISTS idx_users_email_lower")
