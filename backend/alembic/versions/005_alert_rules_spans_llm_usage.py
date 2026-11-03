"""Add alert_rules, spans, and llm_usage tables

Revision ID: 005
Revises: 004
Create Date: 2026-03-12

Phase 16: Production readiness — DB-backed alert rules, APM trace storage,
and LLM cost tracking.
"""
from collections.abc import Sequence

from alembic import op

revision: str = "005"
down_revision: str | None = "004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = [
    # -----------------------------------------------------------------------
    # Alert Rules — DB-backed alert rules
    # -----------------------------------------------------------------------
    """
    CREATE TABLE IF NOT EXISTS alert_rules (
        id TEXT PRIMARY KEY,
        tenant_id TEXT NOT NULL DEFAULT 'default',
        service_name TEXT NOT NULL,
        operation_name TEXT NOT NULL,
        metric_name TEXT NOT NULL,
        condition TEXT NOT NULL DEFAULT 'gt',
        threshold REAL NOT NULL DEFAULT 0.0,
        window_minutes INTEGER NOT NULL DEFAULT 5,
        severity TEXT NOT NULL DEFAULT 'medium',
        enabled INTEGER NOT NULL DEFAULT 1,
        silenced_at TEXT,
        created_by TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT,
        UNIQUE(tenant_id, service_name, operation_name, metric_name)
    )
    """,
    # -----------------------------------------------------------------------
    # Spans — APM trace storage
    # -----------------------------------------------------------------------
    """
    CREATE TABLE IF NOT EXISTS spans (
        id TEXT PRIMARY KEY,
        tenant_id TEXT NOT NULL DEFAULT 'default',
        trace_id TEXT NOT NULL,
        parent_span_id TEXT,
        service_name TEXT NOT NULL,
        operation_name TEXT NOT NULL,
        span_kind TEXT DEFAULT 'INTERNAL',
        status_code TEXT DEFAULT 'OK',
        start_time TEXT NOT NULL,
        end_time TEXT,
        duration_ms REAL NOT NULL DEFAULT 0.0,
        attributes TEXT DEFAULT '{}',
        events TEXT DEFAULT '[]',
        recorded_at TEXT NOT NULL
    )
    """,
    # -----------------------------------------------------------------------
    # LLM Usage — cost tracking
    # -----------------------------------------------------------------------
    """
    CREATE TABLE IF NOT EXISTS llm_usage (
        id TEXT PRIMARY KEY,
        tenant_id TEXT NOT NULL DEFAULT 'default',
        agent_id TEXT,
        action_type TEXT,
        model TEXT NOT NULL,
        provider TEXT NOT NULL,
        input_tokens INTEGER NOT NULL DEFAULT 0,
        output_tokens INTEGER NOT NULL DEFAULT 0,
        total_tokens INTEGER NOT NULL DEFAULT 0,
        cost_usd REAL NOT NULL DEFAULT 0.0,
        latency_ms REAL NOT NULL DEFAULT 0.0,
        success INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL
    )
    """,
]

_INDEXES = [
    # Alert rules indexes
    "CREATE INDEX IF NOT EXISTS idx_alert_rules_tenant ON alert_rules(tenant_id)",
    "CREATE INDEX IF NOT EXISTS idx_alert_rules_service ON alert_rules(service_name)",
    "CREATE INDEX IF NOT EXISTS idx_alert_rules_enabled ON alert_rules(enabled)",
    # Spans indexes
    "CREATE INDEX IF NOT EXISTS idx_spans_tenant ON spans(tenant_id)",
    "CREATE INDEX IF NOT EXISTS idx_spans_trace ON spans(trace_id)",
    "CREATE INDEX IF NOT EXISTS idx_spans_service ON spans(service_name)",
    "CREATE INDEX IF NOT EXISTS idx_spans_time ON spans(recorded_at)",
    "CREATE INDEX IF NOT EXISTS idx_spans_parent ON spans(parent_span_id)",
    "CREATE INDEX IF NOT EXISTS idx_spans_duration ON spans(duration_ms)",
    # LLM usage indexes
    "CREATE INDEX IF NOT EXISTS idx_llm_usage_tenant ON llm_usage(tenant_id)",
    "CREATE INDEX IF NOT EXISTS idx_llm_usage_agent ON llm_usage(agent_id)",
    "CREATE INDEX IF NOT EXISTS idx_llm_usage_time ON llm_usage(created_at)",
    "CREATE INDEX IF NOT EXISTS idx_llm_usage_model ON llm_usage(model)",
]


def upgrade() -> None:
    for stmt in _TABLES:
        op.execute(stmt)
    for stmt in _INDEXES:
        op.execute(stmt)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS llm_usage")
    op.execute("DROP TABLE IF EXISTS spans")
    op.execute("DROP TABLE IF EXISTS alert_rules")
