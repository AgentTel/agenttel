"""Keep who asked for an approval, and which channels have been told, with the request

Revision ID: 021
Revises: 020
Create Date: 2026-12-23

approvals gains asked_by: the person who made the request through a tool, whom its message names. NULL is
any other request, whose message names the agent. And handed: which of the tenant's channels, and the bell,
the request has gone to, by channel id, each with when it turned out to have missed it, if it did
({"<id>": {"missed_at": null}}).
A channel that isn't there yet is owed the request for as long as it waits on a person. NULL is a request
saved before requests went to channels: it stays in the app. Both nullable and additive, and an older image
ignores them: what it saves stays in the app too. The storage bootstrap has the same ADD COLUMN IF NOT
EXISTS for a database that doesn't run Alembic.
"""
from collections.abc import Sequence

from alembic import op

revision: str = "021"
down_revision: str | None = "020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE approvals ADD COLUMN IF NOT EXISTS asked_by TEXT")
    op.execute("ALTER TABLE approvals ADD COLUMN IF NOT EXISTS handed JSONB")


def downgrade() -> None:
    op.execute("ALTER TABLE approvals DROP COLUMN IF EXISTS handed")
    op.execute("ALTER TABLE approvals DROP COLUMN IF EXISTS asked_by")
