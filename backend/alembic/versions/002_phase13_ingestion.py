"""Phase 13 — Ingestion tables, model enrichment, and column additions

Revision ID: 002
Revises: 001
Create Date: 2026-03-07

Adds ingest_keys, telemetry_events, error_classifications tables.
Adds team/domain columns to services, decision attrs to operations.
"""
from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "002"
down_revision: Union[str, None] = "001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # --- ingest_keys ---
    op.create_table(
        "ingest_keys",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("key_hash", sa.Text, unique=True, nullable=False),
        sa.Column("key_prefix", sa.Text, nullable=False),
        sa.Column("client_name", sa.Text, nullable=False, server_default=""),
        sa.Column("environment", sa.Text, nullable=False, server_default=""),
        sa.Column("rate_limit_rpm", sa.Integer, nullable=False, server_default="10000"),
        sa.Column("created_at", sa.Text, nullable=False),
        sa.Column("revoked_at", sa.Text, nullable=True),
    )
    op.create_index("idx_ingest_keys_hash", "ingest_keys", ["key_hash"])

    # --- telemetry_events ---
    op.create_table(
        "telemetry_events",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("trace_id", sa.Text, nullable=True),
        sa.Column("span_id", sa.Text, nullable=True),
        sa.Column("service_name", sa.Text, nullable=False),
        sa.Column("event_type", sa.Text, nullable=False, server_default="log"),
        sa.Column("severity", sa.Text, nullable=False, server_default="INFO"),
        sa.Column("body", sa.Text, nullable=False, server_default=""),
        sa.Column("attributes", sa.Text, nullable=False, server_default="{}"),
        sa.Column("recorded_at", sa.Text, nullable=False),
    )
    op.create_index("idx_telemetry_events_service", "telemetry_events", ["service_name"])
    op.create_index("idx_telemetry_events_ts", "telemetry_events", ["recorded_at"])

    # --- error_classifications ---
    op.create_table(
        "error_classifications",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("service_name", sa.Text, nullable=False),
        sa.Column("error_category", sa.Text, nullable=False),
        sa.Column("root_exception", sa.Text, nullable=True),
        sa.Column("is_retryable", sa.Integer, server_default="0"),
        sa.Column("dependency", sa.Text, nullable=True),
        sa.Column("first_seen", sa.Text, nullable=False),
        sa.Column("last_seen", sa.Text, nullable=False),
        sa.Column("occurrence_count", sa.Integer, server_default="1"),
    )

    # --- Add columns to services ---
    op.add_column("services", sa.Column("team", sa.Text, nullable=True))
    op.add_column("services", sa.Column("domain", sa.Text, nullable=True))

    # --- Add decision attributes to operations ---
    op.add_column(
        "operations",
        sa.Column("retryable", sa.Integer, nullable=False, server_default="0"),
    )
    op.add_column(
        "operations",
        sa.Column("idempotent", sa.Integer, nullable=False, server_default="0"),
    )
    op.add_column(
        "operations",
        sa.Column("fallback_available", sa.Integer, nullable=False, server_default="0"),
    )
    op.add_column(
        "operations",
        sa.Column("escalation_level", sa.Text, nullable=False, server_default="standard"),
    )
    op.add_column(
        "operations",
        sa.Column("runbook_url", sa.Text, nullable=True),
    )


def downgrade() -> None:
    # Drop columns from operations
    op.drop_column("operations", "runbook_url")
    op.drop_column("operations", "escalation_level")
    op.drop_column("operations", "fallback_available")
    op.drop_column("operations", "idempotent")
    op.drop_column("operations", "retryable")

    # Drop columns from services
    op.drop_column("services", "domain")
    op.drop_column("services", "team")

    # Drop new tables
    op.drop_table("error_classifications")
    op.drop_index("idx_telemetry_events_ts", table_name="telemetry_events")
    op.drop_index("idx_telemetry_events_service", table_name="telemetry_events")
    op.drop_table("telemetry_events")
    op.drop_index("idx_ingest_keys_hash", table_name="ingest_keys")
    op.drop_table("ingest_keys")
