"""Add a tenant's own request rate limit, and drop tenants.plan

Revision ID: 016
Revises: 015
Create Date: 2026-11-14

tenants gains rate_limit_rpm: the API requests a minute that tenant's signed-in users get together,
0 for no limit, or NULL for the install's TENANT_RATE_LIMIT_RPM. tenants.plan goes: nothing reads or
writes it. The storage bootstrap adds rate_limit_rpm for a database that doesn't run Alembic and
leaves plan there, unused and filled by its default, as the bootstrap never drops a column.

Not additive: an image from before this revision reads and writes plan. Start the new image first,
then run `alembic upgrade head` (the image never runs Alembic itself). Going back to an older image:
- a database Alembic manages (it has an alembic_version table): run `alembic downgrade 015` first.
  That puts plan back with its old default on every row and drops rate_limit_rpm.
- a database Alembic doesn't manage that an older image created: nothing to do, plan is still there.
- a database this image's bootstrap created: it never had plan, so the older image can't start on it.
  Run `alembic stamp 016`, then `alembic downgrade 015`, first.
"""
from collections.abc import Sequence

from alembic import op

revision: str = "016"
down_revision: str | None = "015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE tenants ADD COLUMN IF NOT EXISTS rate_limit_rpm INTEGER")
    op.execute("ALTER TABLE tenants DROP COLUMN IF EXISTS plan")


def downgrade() -> None:
    op.execute("ALTER TABLE tenants ADD COLUMN IF NOT EXISTS plan TEXT NOT NULL DEFAULT 'free'")
    op.execute("ALTER TABLE tenants DROP COLUMN IF EXISTS rate_limit_rpm")
