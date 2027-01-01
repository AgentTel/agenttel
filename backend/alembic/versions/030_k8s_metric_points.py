"""Add k8s_metric_points: metric points from k8s resources

Revision ID: 030
Revises: 029

The telemetry store keeps data points on a resource that names a k8s object (a pod, container, volume, node,
workload or namespace), of any metric when it has no service.name and of a k8s.* or container.* gauge or sum when
it has one, as the OTel Collector's k8s_cluster and kubeletstats receivers send them, in a table of their own.
One row a point, keyed as telemetry_events is (a batch resent with its dedup token gets the same ids), times
as ISO text, deleted by the retention run with the raw telemetry (RETENTION_RAW_DAYS). service_name is the
resource's service.name as the service's own metric points store it ('' for none): that service's metric series
and latest values read its k8s points too, by the partial index idx_k8s_metric_points_service.

Additive: an older image ignores the table. The storage bootstrap has the same CREATE TABLE IF NOT EXISTS for
a database that doesn't run Alembic.
"""
from collections.abc import Sequence

from alembic import op

revision: str = "030"
down_revision: str | None = "029"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""CREATE TABLE IF NOT EXISTS k8s_metric_points (
    id                  TEXT PRIMARY KEY,
    tenant_id           TEXT NOT NULL,
    cluster             TEXT NOT NULL DEFAULT '',
    namespace           TEXT NOT NULL DEFAULT '',
    object_kind         TEXT NOT NULL,
    object_name         TEXT NOT NULL,
    pod                 TEXT NOT NULL DEFAULT '',
    node                TEXT NOT NULL DEFAULT '',
    workload_kind       TEXT NOT NULL DEFAULT '',
    workload_name       TEXT NOT NULL DEFAULT '',
    metric_name         TEXT NOT NULL,
    attributes          TEXT NOT NULL DEFAULT '{}',
    resource_attributes TEXT NOT NULL DEFAULT '{}',
    value               DOUBLE PRECISION NOT NULL,
    recorded_at         TEXT NOT NULL,
    service_name        TEXT NOT NULL DEFAULT ''
)""")
    op.execute("CREATE INDEX IF NOT EXISTS idx_k8s_metric_points_time ON k8s_metric_points(tenant_id, recorded_at)")
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_k8s_metric_points_namespace "
        "ON k8s_metric_points(tenant_id, namespace, recorded_at)",
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_k8s_metric_points_service "
        "ON k8s_metric_points(tenant_id, service_name, metric_name, recorded_at) WHERE service_name <> ''",
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS k8s_metric_points")
