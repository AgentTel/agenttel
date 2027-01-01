"""SQLAlchemy MetaData that mirrors the tables in the PostgreSQL schema.

This module exists so that both ``alembic/env.py`` and individual migration
scripts can import ``target_metadata`` without pulling in the full
application or its async dependencies.

Every ``Table`` definition below must match the corresponding
``CREATE TABLE`` statement in ``agenttel_server/platform/storage/postgres.py`` exactly.
"""

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Table,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB

target_metadata = MetaData()

# ------------------------------------------------------------------
# services
# ------------------------------------------------------------------
services = Table(
    "services",
    target_metadata,
    Column("name", Text, primary_key=True),
    Column("tier", Text, nullable=False, server_default="standard"),
    Column("first_seen", Text, nullable=True),
    Column("last_seen", Text, nullable=True),
    Column("metadata", Text, nullable=False, server_default="{}"),
)

# ------------------------------------------------------------------
# operations
# ------------------------------------------------------------------
operations = Table(
    "operations",
    target_metadata,
    Column("service_name", Text, ForeignKey("services.name"), primary_key=True),
    Column("name", Text, primary_key=True),
    Column("latency_p50_ms", Float, nullable=False, server_default="0"),
    Column("latency_p99_ms", Float, nullable=False, server_default="0"),
    Column("error_rate", Float, nullable=False, server_default="0"),
    Column("throughput_rpm", Float, nullable=False, server_default="0"),
    Column("last_seen", Text, nullable=True),
)

# ------------------------------------------------------------------
# dependencies
# ------------------------------------------------------------------
dependencies = Table(
    "dependencies",
    target_metadata,
    Column("source", Text, ForeignKey("services.name"), primary_key=True),
    Column("target", Text, primary_key=True),
    Column("operation", Text, nullable=True),
    Column("avg_latency_ms", Float, nullable=False, server_default="0"),
    Column("error_rate", Float, nullable=False, server_default="0"),
)

# ------------------------------------------------------------------
# metrics
# ------------------------------------------------------------------
metrics = Table(
    "metrics",
    target_metadata,
    Column("service_name", Text, primary_key=True),
    Column("operation_name", Text, primary_key=True),
    Column("metric_name", Text, primary_key=True),
    Column("value", Float, nullable=False),
    Column("updated_at", Text, nullable=False),
)

# ------------------------------------------------------------------
# slos
# ------------------------------------------------------------------
slos = Table(
    "slos",
    target_metadata,
    Column("id", Text, primary_key=True),
    Column("name", Text, nullable=False),
    Column("service_name", Text, nullable=False),
    Column("operation_name", Text, nullable=True),
    Column("slo_type", Text, nullable=False),
    Column("target", Float, nullable=False),
    Column("window_days", Integer, nullable=False, server_default="30"),
    Column("latency_objective", Float, nullable=False, server_default="0.99"),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=text("NOW()")),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=text("NOW()")),
    Column("created_by", Text, nullable=False, server_default="manual"),
    Column("removed_at", DateTime(timezone=True), nullable=True),
    Column("removed_by", Text, nullable=True),
)

# ------------------------------------------------------------------
# slo_budgets
# ------------------------------------------------------------------
slo_budgets = Table(
    "slo_budgets",
    target_metadata,
    Column("slo_id", Text, ForeignKey("slos.id"), primary_key=True),
    Column("budget_remaining", Float, nullable=False),
    Column("burn_rate", Float, nullable=True),
    Column("budget_minutes_remaining", Float, nullable=False, server_default="0"),
    Column("computed_at", Text, nullable=False),
    Column("bad", Float, nullable=True),
    Column("total", Float, nullable=True),
    Column("allowed_bad", Float, nullable=True),
    Column("sli_set", Text, nullable=True),
    Column("entry_lookback_days", Integer, nullable=True),
    Column("served_none_last_hour", Boolean, nullable=False, server_default=text("FALSE")),
    Column("at_risk_line", Float, nullable=True),
    Column("alert_cleared_at", Text, nullable=True),
)

# ------------------------------------------------------------------
# slo_proposals
# ------------------------------------------------------------------
slo_proposals = Table(
    "slo_proposals",
    target_metadata,
    Column("id", Text, primary_key=True),
    Column("agent_id", Text, nullable=False),
    Column("service_name", Text, nullable=False),
    Column("operation_name", Text, nullable=False),
    Column("slo_type", Text, nullable=False),
    Column("proposed_target", Float, nullable=False),
    Column("reasoning", Text, nullable=False, server_default=""),
    Column("observed_baseline", Float, nullable=False, server_default="0"),
    Column("headroom_pct", Float, nullable=False, server_default="0"),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=text("NOW()")),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=text("NOW()")),
    Column("status", Text, nullable=False, server_default="pending"),
    Column("latency_objective", Float, nullable=False, server_default="0.99"),
    Column("observed_share", Float, nullable=True),
    Column("observed_share_from", DateTime(timezone=True), nullable=True),
    Column("observed_share_days", Integer, nullable=True),
    Column("agent_target", Float, nullable=True),
    Column("worded_by", Text, nullable=True),
)

# ------------------------------------------------------------------
# incidents
# ------------------------------------------------------------------
incidents = Table(
    "incidents",
    target_metadata,
    Column("id", Text, primary_key=True),
    Column("title", Text, nullable=False),
    Column("severity", Text, nullable=False),
    Column("status", Text, nullable=False, server_default="active"),
    Column("service_name", Text, nullable=False),
    Column("operation_name", Text, nullable=True),
    Column("detected_at", Text, nullable=False),
    Column("resolved_at", Text, nullable=True),
    Column("detected_by", Text, nullable=False, server_default=""),
    Column("context", Text, nullable=False, server_default="{}"),
    Column("slo_impact", Text, nullable=False, server_default="{}"),
)

# ------------------------------------------------------------------
# incident_events
# ------------------------------------------------------------------
incident_events = Table(
    "incident_events",
    target_metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("incident_id", Text, ForeignKey("incidents.id"), nullable=False),
    Column("timestamp", Text, nullable=False),
    Column("source", Text, nullable=False),
    Column("event_type", Text, nullable=False),
    Column("description", Text, nullable=False, server_default=""),
    Column("data", Text, nullable=False, server_default="{}"),
)

# ------------------------------------------------------------------
# approvals
# ------------------------------------------------------------------
approvals = Table(
    "approvals",
    target_metadata,
    Column("id", Text, primary_key=True),
    Column("agent_id", Text, nullable=False),
    Column("action_id", Text, nullable=False),
    Column("action_type", Text, nullable=False),
    Column("description", Text, nullable=False, server_default=""),
    Column("reasoning", Text, nullable=False, server_default=""),
    Column("risk_level", Text, nullable=False, server_default="medium"),
    Column("status", Text, nullable=False, server_default="pending"),
    Column("created_at", Text, nullable=False),
    Column("resolved_at", Text, nullable=True),
    Column("resolved_by", Text, nullable=True),
    Column("asked_by", Text, nullable=True),
    Column("handed", JSONB, nullable=True),
    Column("cycle_id", Text, nullable=True),
    Column("worded_by", Text, nullable=True),
)

# ------------------------------------------------------------------
# audit_entries
# ------------------------------------------------------------------
audit_entries = Table(
    "audit_entries",
    target_metadata,
    Column("id", Text, primary_key=True),
    Column("agent_id", Text, nullable=False),
    Column("action_type", Text, nullable=False),
    Column("description", Text, nullable=False, server_default=""),
    Column("input_data", Text, nullable=False, server_default="{}"),
    Column("output_data", Text, nullable=False, server_default="{}"),
    Column("status", Text, nullable=False),
    Column("duration_ms", Float, nullable=True),
    Column("timestamp", Text, nullable=False),
    Column("cycle_id", Text, nullable=True),
)

# ------------------------------------------------------------------
# notification_channels
# ------------------------------------------------------------------
notification_channels = Table(
    "notification_channels",
    target_metadata,
    Column("id", Text, primary_key=True),
    Column("channel_type", Text, nullable=False),
    Column("enabled", Integer, nullable=False, server_default="1"),
    Column("config", Text, nullable=False, server_default="{}"),
    Column("created_at", Text, nullable=False),
)

# ------------------------------------------------------------------
# notification_history
# ------------------------------------------------------------------
notification_history = Table(
    "notification_history",
    target_metadata,
    Column("id", Text, primary_key=True),
    Column("channel_type", Text, nullable=False),
    Column("recipient", Text, nullable=False),
    Column("subject", Text, nullable=False),
    Column("body", Text, nullable=False, server_default=""),
    Column("status", Text, nullable=False, server_default="sent"),
    Column("created_at", Text, nullable=False),
)

# ------------------------------------------------------------------
# metrics_timeseries
# ------------------------------------------------------------------
metrics_timeseries = Table(
    "metrics_timeseries",
    target_metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("service_name", Text, nullable=False),
    Column("operation_name", Text, nullable=False),
    Column("metric_name", Text, nullable=False),
    Column("value", Float, nullable=False),
    Column("recorded_at", Text, nullable=False),
)

Index(
    "idx_metrics_ts_lookup",
    metrics_timeseries.c.service_name,
    metrics_timeseries.c.operation_name,
    metrics_timeseries.c.metric_name,
    metrics_timeseries.c.recorded_at,
)

# ------------------------------------------------------------------
# metrics_rollups
# ------------------------------------------------------------------
metrics_rollups = Table(
    "metrics_rollups",
    target_metadata,
    Column("service_name", Text, primary_key=True),
    Column("operation_name", Text, primary_key=True),
    Column("metric_name", Text, primary_key=True),
    Column("resolution", Text, primary_key=True),
    Column("bucket_start", Text, primary_key=True),
    Column("min_value", Float, nullable=False),
    Column("max_value", Float, nullable=False),
    Column("avg_value", Float, nullable=False),
    Column("sum_value", Float, nullable=False),
    Column("count", Integer, nullable=False),
)

# ------------------------------------------------------------------
# k8s_metric_points (the telemetry store's; Alembic 030). service_name is the
# resource's service.name ('' for none), read by that service's metric series
# and latest values through the partial index on it.
# ------------------------------------------------------------------
k8s_metric_points = Table(
    "k8s_metric_points",
    target_metadata,
    Column("id", Text, primary_key=True),
    Column("tenant_id", Text, nullable=False),
    Column("cluster", Text, nullable=False, server_default=""),
    Column("namespace", Text, nullable=False, server_default=""),
    Column("object_kind", Text, nullable=False),
    Column("object_name", Text, nullable=False),
    Column("pod", Text, nullable=False, server_default=""),
    Column("node", Text, nullable=False, server_default=""),
    Column("workload_kind", Text, nullable=False, server_default=""),
    Column("workload_name", Text, nullable=False, server_default=""),
    Column("metric_name", Text, nullable=False),
    Column("attributes", Text, nullable=False, server_default="{}"),
    Column("resource_attributes", Text, nullable=False, server_default="{}"),
    Column("value", Float, nullable=False),
    Column("recorded_at", Text, nullable=False),
    Column("service_name", Text, nullable=False, server_default=""),
)

Index("idx_k8s_metric_points_time", k8s_metric_points.c.tenant_id, k8s_metric_points.c.recorded_at)
Index(
    "idx_k8s_metric_points_namespace",
    k8s_metric_points.c.tenant_id,
    k8s_metric_points.c.namespace,
    k8s_metric_points.c.recorded_at,
)
Index(
    "idx_k8s_metric_points_service",
    k8s_metric_points.c.tenant_id,
    k8s_metric_points.c.service_name,
    k8s_metric_points.c.metric_name,
    k8s_metric_points.c.recorded_at,
    postgresql_where=text("service_name <> ''"),
)

# ------------------------------------------------------------------
# k8s_events (the telemetry store's; Alembic 031, detail_codes 032)
# ------------------------------------------------------------------
k8s_events = Table(
    "k8s_events",
    target_metadata,
    Column("id", Text, primary_key=True),
    Column("tenant_id", Text, nullable=False),
    Column("cluster", Text, nullable=False, server_default=""),
    Column("namespace", Text, nullable=False, server_default=""),
    Column("uid", Text, nullable=False),
    Column("object_kind", Text, nullable=False, server_default=""),
    Column("object_name", Text, nullable=False, server_default=""),
    Column("reason", Text, nullable=False, server_default=""),
    Column("type", Text, nullable=False, server_default=""),
    Column("count", Integer, nullable=False, server_default="1"),
    Column("recorded_at", Text, nullable=False),  # the observation's time
    Column("first_seen_at", Text, nullable=False),  # when the event first happened, as k8s reports it
    # The codes of the fixed phrases Kubernetes wrote in its message (the telemetry store's k8s.py), sorted and
    # joined by ","; '' for none. No text of the message.
    Column("detail_codes", Text, nullable=False, server_default=""),
)

Index("idx_k8s_events_time", k8s_events.c.tenant_id, k8s_events.c.recorded_at)

# ------------------------------------------------------------------
# tasks
# ------------------------------------------------------------------
tasks = Table(
    "tasks",
    target_metadata,
    Column("id", Text, primary_key=True),
    Column("task_type", Text, nullable=False),
    Column("status", Text, nullable=False, server_default="pending"),
    Column("params", Text, nullable=False, server_default="{}"),
    Column("result", Text, nullable=True),
    Column("error", Text, nullable=True),
    Column("created_at", Text, nullable=False),
    Column("started_at", Text, nullable=True),
    Column("completed_at", Text, nullable=True),
    Column("progress", Float, nullable=False, server_default="0.0"),
)

Index("idx_tasks_status", tasks.c.status)
Index("idx_tasks_type", tasks.c.task_type)

# ------------------------------------------------------------------
# incident_correlations
# ------------------------------------------------------------------
incident_correlations = Table(
    "incident_correlations",
    target_metadata,
    Column("id", Text, primary_key=True),
    Column(
        "source_incident_id",
        Text,
        ForeignKey("incidents.id"),
        nullable=False,
    ),
    Column(
        "target_incident_id",
        Text,
        ForeignKey("incidents.id"),
        nullable=False,
    ),
    Column("correlation_type", Text, nullable=False),
    Column("correlation_score", Float, nullable=False),
    Column("explanation", Text, nullable=False, server_default=""),
    Column("created_at", Text, nullable=False),
)

Index(
    "idx_correlations_source",
    incident_correlations.c.source_incident_id,
)
Index(
    "idx_correlations_target",
    incident_correlations.c.target_incident_id,
)

# ------------------------------------------------------------------
# health_scores
# ------------------------------------------------------------------
health_scores = Table(
    "health_scores",
    target_metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("service_name", Text, nullable=False),
    Column("overall_score", Float, nullable=False),
    Column("status", Text, nullable=False),
    Column("components", Text, nullable=False, server_default="{}"),
    Column("computed_at", Text, nullable=False),
)

Index(
    "idx_health_scores_service",
    health_scores.c.service_name,
    health_scores.c.computed_at,
)

# ------------------------------------------------------------------
# alert_rules
# ------------------------------------------------------------------
alert_rules = Table(
    "alert_rules",
    target_metadata,
    Column("id", Text, primary_key=True),
    Column("tenant_id", Text, nullable=False, server_default="default"),
    Column("service_name", Text, nullable=False),
    Column("operation_name", Text, nullable=False),
    Column("metric_name", Text, nullable=False),
    Column("condition", Text, nullable=False, server_default="gt"),
    Column("threshold", Float, nullable=False),
    Column("window_minutes", Integer, nullable=False, server_default="5"),
    Column("severity", Text, nullable=False, server_default="medium"),
    Column("enabled", Integer, nullable=False, server_default="1"),
    Column("silenced_at", Text, nullable=True),
    Column("silence_reason", Text, nullable=True),
    Column("created_by", Text, nullable=False, server_default="agent"),
    Column("created_at", Text, nullable=False),
    Column("updated_at", Text, nullable=False),
    Column("silenced_until", Text, nullable=True),
    Column("for_minutes", Integer, nullable=False, server_default="0"),
    Column("clear_threshold", Float, nullable=True),
)

Index("idx_alert_rules_tenant", alert_rules.c.tenant_id)
Index("idx_alert_rules_service", alert_rules.c.tenant_id, alert_rules.c.service_name)
Index("idx_alert_rules_enabled", alert_rules.c.tenant_id, alert_rules.c.enabled)
Index(
    "uq_alert_rules_metric",
    alert_rules.c.tenant_id,
    alert_rules.c.service_name,
    alert_rules.c.operation_name,
    alert_rules.c.metric_name,
    unique=True,
)

# ------------------------------------------------------------------
# alert_history: each change of an alert (Alembic 029)
# ------------------------------------------------------------------
alert_history = Table(
    "alert_history",
    target_metadata,
    Column("id", Text, primary_key=True),
    Column("tenant_id", Text, nullable=False),
    Column("source", Text, nullable=False),
    Column("alert_key", Text, nullable=False),
    Column("change", Text, nullable=False),
    Column("channel", Text, nullable=False, server_default=""),
    Column("service", Text, nullable=False, server_default=""),
    Column("severity", Text, nullable=False, server_default=""),
    Column("details", JSONB, nullable=False, server_default=text("'{}'")),
    Column("cycle_id", Text, nullable=True),
    Column("changed_at", DateTime(timezone=True), nullable=False),
    Column("recorded_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
)

Index(
    "uq_alert_history_change",
    alert_history.c.tenant_id,
    alert_history.c.source,
    alert_history.c.alert_key,
    alert_history.c.change,
    alert_history.c.channel,
    unique=True,
)
Index("idx_alert_history_tenant_time", alert_history.c.tenant_id, alert_history.c.changed_at.desc())
