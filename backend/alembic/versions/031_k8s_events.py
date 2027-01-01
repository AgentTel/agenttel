"""Add k8s_events: observations of k8s Events, from the logs that carry them

Revision ID: 031
Revises: 030

The telemetry store keeps each k8s Event a log record carries (the OTel Collector's k8sobjects and k8s_events
receivers send them as logs) in a table of its own, beside the log record: one row an observation, keyed as
telemetry_events is (a batch resent with its dedup token gets the same ids), times as ISO text, deleted by the
retention run with the logs (RETENTION_EVENT_DAYS). recorded_at is the observation's time (the log record's);
first_seen_at is when the event first happened, as Kubernetes reports it, else the observation's time.

Additive: an older image ignores the table. The storage bootstrap has the same CREATE TABLE IF NOT EXISTS for
a database that doesn't run Alembic.
"""
from collections.abc import Sequence

from alembic import op

revision: str = "031"
down_revision: str | None = "030"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""CREATE TABLE IF NOT EXISTS k8s_events (
    id           TEXT PRIMARY KEY,
    tenant_id    TEXT NOT NULL,
    cluster      TEXT NOT NULL DEFAULT '',
    namespace    TEXT NOT NULL DEFAULT '',
    uid          TEXT NOT NULL,
    object_kind  TEXT NOT NULL DEFAULT '',
    object_name  TEXT NOT NULL DEFAULT '',
    reason       TEXT NOT NULL DEFAULT '',
    type         TEXT NOT NULL DEFAULT '',
    count        INTEGER NOT NULL DEFAULT 1,
    recorded_at  TEXT NOT NULL,
    first_seen_at TEXT NOT NULL
)""")
    op.execute("CREATE INDEX IF NOT EXISTS idx_k8s_events_time ON k8s_events(tenant_id, recorded_at)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS k8s_events")
