"""Initial schema — snapshot of all tables from storage.py

Revision ID: 001
Revises: None
Create Date: 2026-03-03

This migration creates every table that ``app.data.storage.Storage.initialize()``
currently creates via its ``_SCHEMA`` constant.  Running this on a fresh database
produces the exact same schema.
"""
from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "001"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # --- services ---
    op.create_table(
        "services",
        sa.Column("name", sa.Text, primary_key=True),
        sa.Column("tier", sa.Text, nullable=False, server_default="standard"),
        sa.Column("first_seen", sa.Text, nullable=True),
        sa.Column("last_seen", sa.Text, nullable=True),
        sa.Column("metadata", sa.Text, nullable=False, server_default="{}"),
    )

    # --- operations ---
    op.create_table(
        "operations",
        sa.Column(
            "service_name",
            sa.Text,
            sa.ForeignKey("services.name"),
            primary_key=True,
        ),
        sa.Column("name", sa.Text, primary_key=True),
        sa.Column("latency_p50_ms", sa.Float, nullable=False, server_default="0"),
        sa.Column("latency_p99_ms", sa.Float, nullable=False, server_default="0"),
        sa.Column("error_rate", sa.Float, nullable=False, server_default="0"),
        sa.Column("throughput_rpm", sa.Float, nullable=False, server_default="0"),
        sa.Column("last_seen", sa.Text, nullable=True),
    )

    # --- dependencies ---
    op.create_table(
        "dependencies",
        sa.Column(
            "source",
            sa.Text,
            sa.ForeignKey("services.name"),
            primary_key=True,
        ),
        sa.Column("target", sa.Text, primary_key=True),
        sa.Column("operation", sa.Text, nullable=True),
        sa.Column("avg_latency_ms", sa.Float, nullable=False, server_default="0"),
        sa.Column("error_rate", sa.Float, nullable=False, server_default="0"),
    )

    # --- metrics ---
    op.create_table(
        "metrics",
        sa.Column("service_name", sa.Text, primary_key=True),
        sa.Column("operation_name", sa.Text, primary_key=True),
        sa.Column("metric_name", sa.Text, primary_key=True),
        sa.Column("value", sa.Float, nullable=False),
        sa.Column("updated_at", sa.Text, nullable=False),
    )

    # --- slos ---
    op.create_table(
        "slos",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("service_name", sa.Text, nullable=False),
        sa.Column("operation_name", sa.Text, nullable=True),
        sa.Column("slo_type", sa.Text, nullable=False),
        sa.Column("target", sa.Float, nullable=False),
        sa.Column("window_days", sa.Integer, nullable=False, server_default="30"),
        sa.Column("created_at", sa.Text, nullable=False),
        sa.Column("created_by", sa.Text, nullable=False, server_default="manual"),
    )

    # --- slo_budgets ---
    op.create_table(
        "slo_budgets",
        sa.Column(
            "slo_id",
            sa.Text,
            sa.ForeignKey("slos.id"),
            primary_key=True,
        ),
        sa.Column("budget_remaining", sa.Float, nullable=False),
        sa.Column("burn_rate", sa.Float, nullable=False),
        sa.Column(
            "budget_minutes_remaining",
            sa.Float,
            nullable=False,
            server_default="0",
        ),
        sa.Column("computed_at", sa.Text, nullable=False),
    )

    # --- slo_proposals ---
    op.create_table(
        "slo_proposals",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("agent_id", sa.Text, nullable=False),
        sa.Column("service_name", sa.Text, nullable=False),
        sa.Column("operation_name", sa.Text, nullable=False),
        sa.Column("slo_type", sa.Text, nullable=False),
        sa.Column("proposed_target", sa.Float, nullable=False),
        sa.Column("reasoning", sa.Text, nullable=False, server_default=""),
        sa.Column("observed_baseline", sa.Float, nullable=False, server_default="0"),
        sa.Column("headroom_pct", sa.Float, nullable=False, server_default="0"),
        sa.Column("created_at", sa.Text, nullable=False),
        sa.Column("status", sa.Text, nullable=False, server_default="pending"),
    )

    # --- incidents ---
    op.create_table(
        "incidents",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("title", sa.Text, nullable=False),
        sa.Column("severity", sa.Text, nullable=False),
        sa.Column("status", sa.Text, nullable=False, server_default="active"),
        sa.Column("service_name", sa.Text, nullable=False),
        sa.Column("operation_name", sa.Text, nullable=True),
        sa.Column("detected_at", sa.Text, nullable=False),
        sa.Column("resolved_at", sa.Text, nullable=True),
        sa.Column("detected_by", sa.Text, nullable=False, server_default=""),
        sa.Column("context", sa.Text, nullable=False, server_default="{}"),
        sa.Column("slo_impact", sa.Text, nullable=False, server_default="{}"),
    )

    # --- incident_events ---
    op.create_table(
        "incident_events",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column(
            "incident_id",
            sa.Text,
            sa.ForeignKey("incidents.id"),
            nullable=False,
        ),
        sa.Column("timestamp", sa.Text, nullable=False),
        sa.Column("source", sa.Text, nullable=False),
        sa.Column("event_type", sa.Text, nullable=False),
        sa.Column("description", sa.Text, nullable=False, server_default=""),
        sa.Column("data", sa.Text, nullable=False, server_default="{}"),
    )

    # --- approvals ---
    op.create_table(
        "approvals",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("agent_id", sa.Text, nullable=False),
        sa.Column("action_id", sa.Text, nullable=False),
        sa.Column("action_type", sa.Text, nullable=False),
        sa.Column("description", sa.Text, nullable=False, server_default=""),
        sa.Column("reasoning", sa.Text, nullable=False, server_default=""),
        sa.Column("risk_level", sa.Text, nullable=False, server_default="medium"),
        sa.Column("status", sa.Text, nullable=False, server_default="pending"),
        sa.Column("created_at", sa.Text, nullable=False),
        sa.Column("resolved_at", sa.Text, nullable=True),
        sa.Column("resolved_by", sa.Text, nullable=True),
    )

    # --- audit_entries ---
    op.create_table(
        "audit_entries",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("agent_id", sa.Text, nullable=False),
        sa.Column("action_type", sa.Text, nullable=False),
        sa.Column("description", sa.Text, nullable=False, server_default=""),
        sa.Column("input_data", sa.Text, nullable=False, server_default="{}"),
        sa.Column("output_data", sa.Text, nullable=False, server_default="{}"),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("duration_ms", sa.Float, nullable=True),
        sa.Column("timestamp", sa.Text, nullable=False),
    )

    # --- notification_channels ---
    op.create_table(
        "notification_channels",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("channel_type", sa.Text, nullable=False),
        sa.Column("enabled", sa.Integer, nullable=False, server_default="1"),
        sa.Column("config", sa.Text, nullable=False, server_default="{}"),
        sa.Column("created_at", sa.Text, nullable=False),
    )

    # --- notification_history ---
    op.create_table(
        "notification_history",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("channel_type", sa.Text, nullable=False),
        sa.Column("recipient", sa.Text, nullable=False),
        sa.Column("subject", sa.Text, nullable=False),
        sa.Column("body", sa.Text, nullable=False, server_default=""),
        sa.Column("status", sa.Text, nullable=False, server_default="sent"),
        sa.Column("created_at", sa.Text, nullable=False),
    )

    # --- metrics_timeseries ---
    op.create_table(
        "metrics_timeseries",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("service_name", sa.Text, nullable=False),
        sa.Column("operation_name", sa.Text, nullable=False),
        sa.Column("metric_name", sa.Text, nullable=False),
        sa.Column("value", sa.Float, nullable=False),
        sa.Column("recorded_at", sa.Text, nullable=False),
    )

    op.create_index(
        "idx_metrics_ts_lookup",
        "metrics_timeseries",
        ["service_name", "operation_name", "metric_name", "recorded_at"],
    )

    # --- metrics_rollups ---
    op.create_table(
        "metrics_rollups",
        sa.Column("service_name", sa.Text, primary_key=True),
        sa.Column("operation_name", sa.Text, primary_key=True),
        sa.Column("metric_name", sa.Text, primary_key=True),
        sa.Column("resolution", sa.Text, primary_key=True),
        sa.Column("bucket_start", sa.Text, primary_key=True),
        sa.Column("min_value", sa.Float, nullable=False),
        sa.Column("max_value", sa.Float, nullable=False),
        sa.Column("avg_value", sa.Float, nullable=False),
        sa.Column("sum_value", sa.Float, nullable=False),
        sa.Column("count", sa.Integer, nullable=False),
    )

    # --- tasks ---
    op.create_table(
        "tasks",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("task_type", sa.Text, nullable=False),
        sa.Column("status", sa.Text, nullable=False, server_default="pending"),
        sa.Column("params", sa.Text, nullable=False, server_default="{}"),
        sa.Column("result", sa.Text, nullable=True),
        sa.Column("error", sa.Text, nullable=True),
        sa.Column("created_at", sa.Text, nullable=False),
        sa.Column("started_at", sa.Text, nullable=True),
        sa.Column("completed_at", sa.Text, nullable=True),
        sa.Column("progress", sa.Float, nullable=False, server_default="0.0"),
    )

    op.create_index("idx_tasks_status", "tasks", ["status"])
    op.create_index("idx_tasks_type", "tasks", ["task_type"])

    # --- incident_correlations ---
    op.create_table(
        "incident_correlations",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column(
            "source_incident_id",
            sa.Text,
            sa.ForeignKey("incidents.id"),
            nullable=False,
        ),
        sa.Column(
            "target_incident_id",
            sa.Text,
            sa.ForeignKey("incidents.id"),
            nullable=False,
        ),
        sa.Column("correlation_type", sa.Text, nullable=False),
        sa.Column("correlation_score", sa.Float, nullable=False),
        sa.Column("explanation", sa.Text, nullable=False, server_default=""),
        sa.Column("created_at", sa.Text, nullable=False),
    )

    op.create_index(
        "idx_correlations_source",
        "incident_correlations",
        ["source_incident_id"],
    )
    op.create_index(
        "idx_correlations_target",
        "incident_correlations",
        ["target_incident_id"],
    )

    # --- health_scores ---
    op.create_table(
        "health_scores",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("service_name", sa.Text, nullable=False),
        sa.Column("overall_score", sa.Float, nullable=False),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("components", sa.Text, nullable=False, server_default="{}"),
        sa.Column("computed_at", sa.Text, nullable=False),
    )

    op.create_index(
        "idx_health_scores_service",
        "health_scores",
        ["service_name", "computed_at"],
    )


def downgrade() -> None:
    # Drop in reverse dependency order.
    # Tables with foreign keys are dropped before the tables they reference.
    op.drop_index("idx_health_scores_service", table_name="health_scores")
    op.drop_table("health_scores")

    op.drop_index("idx_correlations_target", table_name="incident_correlations")
    op.drop_index("idx_correlations_source", table_name="incident_correlations")
    op.drop_table("incident_correlations")

    op.drop_index("idx_tasks_type", table_name="tasks")
    op.drop_index("idx_tasks_status", table_name="tasks")
    op.drop_table("tasks")

    op.drop_table("metrics_rollups")

    op.drop_index("idx_metrics_ts_lookup", table_name="metrics_timeseries")
    op.drop_table("metrics_timeseries")

    op.drop_table("notification_history")
    op.drop_table("notification_channels")
    op.drop_table("audit_entries")
    op.drop_table("approvals")
    op.drop_table("incident_events")
    op.drop_table("incidents")
    op.drop_table("slo_proposals")
    op.drop_table("slo_budgets")
    op.drop_table("slos")
    op.drop_table("metrics")
    op.drop_table("dependencies")
    op.drop_table("operations")
    op.drop_table("services")
