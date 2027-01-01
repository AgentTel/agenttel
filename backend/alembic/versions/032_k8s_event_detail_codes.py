"""Add k8s_events.detail_codes: which of Kubernetes' fixed phrases each event's message held

Revision ID: 032
Revises: 031

Log ingest reads a k8s Event's message once, for a closed list of phrases Kubernetes writes (the telemetry store's
k8s.py, K8S_EVENT_DETAIL_PHRASES), and keeps a code for each one found: detail_codes holds those codes, sorted
and joined by ",", '' for none. It holds no text of the message. Rows stored before have ''.

Additive: an older image ignores the column. The storage bootstrap has the same ALTER TABLE ... ADD COLUMN IF NOT
EXISTS for a database that doesn't run Alembic.
"""
from collections.abc import Sequence

from alembic import op

revision: str = "032"
down_revision: str | None = "031"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE k8s_events ADD COLUMN IF NOT EXISTS detail_codes TEXT NOT NULL DEFAULT ''")


def downgrade() -> None:
    op.execute("ALTER TABLE k8s_events DROP COLUMN IF EXISTS detail_codes")
