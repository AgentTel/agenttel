"""PostgreSQL storage backend: the control plane.

Uses asyncpg for async access with connection pooling.  Delegates to
repository classes via the AsyncpgPoolWrapper which auto-converts
``?`` → ``$N`` placeholders.

Telemetry (spans, logs, metric points) is read and written through the
telemetry store (platform/telemetry_store/), not through this class.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any

from agenttel_server.models.agent import AgentConfig
from agenttel_server.models.alert_history import AlertHistoryEntry
from agenttel_server.models.approval import (
    ApprovalCount,
    ApprovalRequest,
    ApprovalStatus,
    HandoverRecord,
    WaitingHandover,
)
from agenttel_server.models.audit import (
    AuditActivityCount,
    AuditEntry,
    AuditPage,
    AuditQuery,
    ProposalWaitEnd,
)
from agenttel_server.models.deployment import DeployFreeze, Deployment
from agenttel_server.models.incident import Incident, IncidentContext, IncidentEvent, Severity
from agenttel_server.models.notification import NotificationChannel, NotificationRecord
from agenttel_server.models.service import Operation, Service, ServiceSightings
from agenttel_server.models.slo import (
    SLO_REMOVED_REASON,
    CorrectionWindow,
    RemovedSlo,
    SloBudget,
    SloDefinition,
    SloProposal,
    SloRemoval,
)
from agenttel_server.models.telemetry_store import ServiceEdge
from agenttel_server.platform.agent_cycle import current_cycle_id
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.storage.base import UNCHANGED, StorageBackend, Unchanged
from agenttel_server.platform.storage.connection import AsyncpgPoolWrapper
from agenttel_server.platform.storage.repositories import (
    AgentMemoryRepository,
    AgentSettingsRepository,
    AlertHistoryRepository,
    AlertRuleRepository,
    ApprovalRepository,
    AuditRepository,
    CorrectionWindowRepository,
    DeployFreezeRepository,
    DeploymentRepository,
    HealthRepository,
    IncidentRepository,
    IngestUsageRepository,
    LLMUsageRepository,
    MetricsRepository,
    NotificationRepository,
    ServiceRepository,
    SloRepository,
)
from agenttel_server.platform.storage.tenant_rows import refuse_another_tenants_row

logger = logging.getLogger(__name__)

# One email per user, ignoring capitals: sign-in looks an email up that way (and the index serves
# it). A database that already has two users with one email under different capitals can't take
# the unique index; it gets a plain one, that email signs in neither, and every user made from
# then on is checked (AuthStorage.create_user). Alembic 015 runs the same block.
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

# PostgreSQL schema.
# Uses SERIAL for autoincrement, TIMESTAMPTZ for timestamps,
# DOUBLE PRECISION for floating-point values.
_PG_SCHEMA = """
CREATE TABLE IF NOT EXISTS tenants (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    slug TEXT UNIQUE NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT
);
-- The tenant's own request rate limit (requests a minute, 0 = none); NULL: TENANT_RATE_LIMIT_RPM.
ALTER TABLE tenants ADD COLUMN IF NOT EXISTS rate_limit_rpm INTEGER;

CREATE TABLE IF NOT EXISTS services (
    name        TEXT NOT NULL,
    tenant_id   TEXT NOT NULL DEFAULT 'default',
    tier        TEXT NOT NULL DEFAULT 'standard',
    first_seen  TEXT,
    last_seen   TEXT,
    metadata    TEXT NOT NULL DEFAULT '{}',
    team        TEXT,
    domain      TEXT,
    PRIMARY KEY (tenant_id, name)
);

CREATE TABLE IF NOT EXISTS operations (
    service_name TEXT NOT NULL,
    tenant_id   TEXT NOT NULL DEFAULT 'default',
    name         TEXT NOT NULL,
    latency_p50_ms  DOUBLE PRECISION NOT NULL DEFAULT 0,
    latency_p99_ms  DOUBLE PRECISION NOT NULL DEFAULT 0,
    error_rate      DOUBLE PRECISION NOT NULL DEFAULT 0,
    throughput_rpm  DOUBLE PRECISION NOT NULL DEFAULT 0,
    last_seen       TEXT,
    retryable       INTEGER NOT NULL DEFAULT 0,
    idempotent      INTEGER NOT NULL DEFAULT 0,
    fallback_available INTEGER NOT NULL DEFAULT 0,
    escalation_level TEXT NOT NULL DEFAULT 'standard',
    runbook_url     TEXT,
    PRIMARY KEY (tenant_id, service_name, name)
);

CREATE TABLE IF NOT EXISTS dependencies (
    source       TEXT NOT NULL,
    tenant_id   TEXT NOT NULL DEFAULT 'default',
    target       TEXT NOT NULL,
    operation    TEXT,
    avg_latency_ms DOUBLE PRECISION NOT NULL DEFAULT 0,
    error_rate     DOUBLE PRECISION NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant_id, source, target)
);

CREATE TABLE IF NOT EXISTS metrics (
    service_name   TEXT NOT NULL,
    tenant_id      TEXT NOT NULL DEFAULT 'default',
    operation_name TEXT NOT NULL,
    metric_name    TEXT NOT NULL,
    value          DOUBLE PRECISION NOT NULL,
    updated_at     TEXT NOT NULL,
    PRIMARY KEY (tenant_id, service_name, operation_name, metric_name)
);

CREATE TABLE IF NOT EXISTS slos (
    id             TEXT PRIMARY KEY,
    tenant_id      TEXT NOT NULL DEFAULT 'default',
    name           TEXT NOT NULL,
    service_name   TEXT NOT NULL,
    operation_name TEXT,
    slo_type       TEXT NOT NULL,
    target         DOUBLE PRECISION NOT NULL,
    window_days    INTEGER NOT NULL DEFAULT 30,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by     TEXT NOT NULL DEFAULT 'manual'
);
-- Set when a person removes the SLO. The row and its history stay; reads leave it out.
ALTER TABLE slos ADD COLUMN IF NOT EXISTS removed_at TIMESTAMPTZ;
ALTER TABLE slos ADD COLUMN IF NOT EXISTS removed_by TEXT;

CREATE TABLE IF NOT EXISTS slo_budgets (
    slo_id                  TEXT PRIMARY KEY,
    budget_remaining        DOUBLE PRECISION NOT NULL,
    burn_rate               DOUBLE PRECISION NOT NULL,
    budget_minutes_remaining DOUBLE PRECISION NOT NULL DEFAULT 0,
    computed_at             TEXT NOT NULL,
    FOREIGN KEY (slo_id) REFERENCES slos(id)
);

-- Fewer than 5 requests in the SLO window (none, or too few to measure): no budget to report.
ALTER TABLE slo_budgets ADD COLUMN IF NOT EXISTS has_data BOOLEAN NOT NULL DEFAULT TRUE;
-- Dependency calls measured from traces by the derive pass, beside the SDK's
-- declared avg_latency_ms and error_rate, so neither writer overwrites the other.
ALTER TABLE dependencies ADD COLUMN IF NOT EXISTS kind TEXT;
ALTER TABLE dependencies ADD COLUMN IF NOT EXISTS calls DOUBLE PRECISION;
ALTER TABLE dependencies ADD COLUMN IF NOT EXISTS errors DOUBLE PRECISION;
ALTER TABLE dependencies ADD COLUMN IF NOT EXISTS p50_ms DOUBLE PRECISION;
ALTER TABLE dependencies ADD COLUMN IF NOT EXISTS p99_ms DOUBLE PRECISION;
ALTER TABLE dependencies ADD COLUMN IF NOT EXISTS window_seconds DOUBLE PRECISION;
ALTER TABLE dependencies ADD COLUMN IF NOT EXISTS measured_at TEXT;
-- Rows from before edges were measured from traces were all declared (by the SDK or discovery).
ALTER TABLE dependencies ADD COLUMN IF NOT EXISTS declared BOOLEAN NOT NULL DEFAULT TRUE;
-- The span kind an operation was discovered from: only entry operations get SLOs.
ALTER TABLE operations ADD COLUMN IF NOT EXISTS span_kind TEXT NOT NULL DEFAULT '';
-- The telemetry store's history starts inside the SLO window: the budget covers from here.
ALTER TABLE slo_budgets ADD COLUMN IF NOT EXISTS covered_from TEXT;
-- Under 24 h of history: shown, but no zones, warnings or freezes.
ALTER TABLE slo_budgets ADD COLUMN IF NOT EXISTS warming_up BOOLEAN NOT NULL DEFAULT FALSE;
-- One status for every screen (platform/slo/status.py), since when it holds, and the
-- answer row's figures.
ALTER TABLE slo_budgets ADD COLUMN IF NOT EXISTS warming_up_until TEXT;
ALTER TABLE slo_budgets ADD COLUMN IF NOT EXISTS status TEXT;
ALTER TABLE slo_budgets ADD COLUMN IF NOT EXISTS status_reason TEXT;
ALTER TABLE slo_budgets ADD COLUMN IF NOT EXISTS status_since TEXT;
ALTER TABLE slo_budgets ADD COLUMN IF NOT EXISTS firing_alert TEXT;
-- Every row of the burn table, measured with firing_alert so they can't disagree.
ALTER TABLE slo_budgets ADD COLUMN IF NOT EXISTS burn_windows TEXT;
-- No requests in the last hour: no burn rate to report, never a rate of zero.
ALTER TABLE slo_budgets ALTER COLUMN burn_rate DROP NOT NULL;
ALTER TABLE slo_budgets ADD COLUMN IF NOT EXISTS sli DOUBLE PRECISION;
ALTER TABLE slo_budgets ADD COLUMN IF NOT EXISTS p99_ms DOUBLE PRECISION;
ALTER TABLE slo_budgets ADD COLUMN IF NOT EXISTS exhaustion_hours DOUBLE PRECISION;
ALTER TABLE slo_budgets ADD COLUMN IF NOT EXISTS p99_at TEXT;
ALTER TABLE slo_budgets ADD COLUMN IF NOT EXISTS low_traffic BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE slo_budgets ADD COLUMN IF NOT EXISTS stale_since TEXT;
-- Which set the SLI counted: 'served' or 'all', NULL before the rule (every span), how many
-- days back the store looked to decide it, and whether the last hour served none while other spans went on.
ALTER TABLE slo_budgets ADD COLUMN IF NOT EXISTS sli_set TEXT;
ALTER TABLE slo_budgets ADD COLUMN IF NOT EXISTS entry_lookback_days INTEGER;
ALTER TABLE slo_budgets ADD COLUMN IF NOT EXISTS served_none_last_hour BOOLEAN NOT NULL DEFAULT FALSE;
-- The budget left at or under which the status reads at_risk: the Error Budget agent's yellow line for
-- the SLO's service when it was measured. NULL before it was kept: the default line, 25%.
ALTER TABLE slo_budgets ADD COLUMN IF NOT EXISTS at_risk_line DOUBLE PRECISION;
-- When a burn alert last stopped firing on the SLO. NULL while one fires, and before any has.
ALTER TABLE slo_budgets ADD COLUMN IF NOT EXISTS alert_cleared_at TEXT;
-- Budgets saved before statuses existed: status.slo_status without alerts, until the
-- SLO agent's next run (every 30 s) saves the real one. Touches only rows with none.
UPDATE slo_budgets SET
  status = CASE WHEN NOT has_data THEN 'no_data' WHEN warming_up THEN 'warming_up'
                WHEN budget_remaining <= 0 THEN 'breached' WHEN budget_remaining <= 0.25 THEN 'at_risk'
                ELSE 'healthy' END,
  status_since = computed_at
WHERE status IS NULL;
-- A service's status (the worst of its SLOs') and when it last changed: recorded by the
-- worker after the SLO agent saves budgets, never by an API read (platform/service_summary.py).
ALTER TABLE services ADD COLUMN IF NOT EXISTS status TEXT;
ALTER TABLE services ADD COLUMN IF NOT EXISTS status_since TIMESTAMPTZ;

CREATE TABLE IF NOT EXISTS slo_proposals (
    id               TEXT PRIMARY KEY,
    tenant_id        TEXT NOT NULL DEFAULT 'default',
    agent_id         TEXT NOT NULL,
    service_name     TEXT NOT NULL,
    operation_name   TEXT NOT NULL,
    slo_type         TEXT NOT NULL,
    proposed_target  DOUBLE PRECISION NOT NULL,
    reasoning        TEXT NOT NULL DEFAULT '',
    observed_baseline DOUBLE PRECISION NOT NULL DEFAULT 0,
    headroom_pct     DOUBLE PRECISION NOT NULL DEFAULT 0,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    status           TEXT NOT NULL DEFAULT 'pending'
);

CREATE TABLE IF NOT EXISTS incidents (
    id              TEXT PRIMARY KEY,
    tenant_id       TEXT NOT NULL DEFAULT 'default',
    title           TEXT NOT NULL,
    severity        TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'active',
    service_name    TEXT NOT NULL,
    operation_name  TEXT,
    detected_at     TEXT NOT NULL,
    resolved_at     TEXT,
    detected_by     TEXT NOT NULL DEFAULT '',
    context         TEXT NOT NULL DEFAULT '{}',
    slo_impact      TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS incident_events (
    id           SERIAL PRIMARY KEY,
    incident_id  TEXT NOT NULL,
    tenant_id    TEXT NOT NULL DEFAULT 'default',
    timestamp    TEXT NOT NULL,
    source       TEXT NOT NULL,
    event_type   TEXT NOT NULL,
    description  TEXT NOT NULL DEFAULT '',
    data         TEXT NOT NULL DEFAULT '{}',
    FOREIGN KEY (incident_id) REFERENCES incidents(id)
);

CREATE TABLE IF NOT EXISTS approvals (
    id           TEXT PRIMARY KEY,
    tenant_id    TEXT NOT NULL DEFAULT 'default',
    agent_id     TEXT NOT NULL,
    action_id    TEXT NOT NULL,
    action_type  TEXT NOT NULL,
    description  TEXT NOT NULL DEFAULT '',
    reasoning    TEXT NOT NULL DEFAULT '',
    risk_level   TEXT NOT NULL DEFAULT 'medium',
    status       TEXT NOT NULL DEFAULT 'pending',
    created_at   TEXT NOT NULL,
    resolved_at  TEXT,
    resolved_by  TEXT
);
-- The action itself, so approving runs it, and what happened when it ran.
ALTER TABLE approvals ADD COLUMN IF NOT EXISTS params JSONB NOT NULL DEFAULT '{}';
ALTER TABLE approvals ADD COLUMN IF NOT EXISTS execution_status TEXT;
ALTER TABLE approvals ADD COLUMN IF NOT EXISTS execution_result TEXT;
ALTER TABLE approvals ADD COLUMN IF NOT EXISTS executed_at TEXT;
-- Why it closed without anyone deciding on it (status expired): "SLO removed".
ALTER TABLE approvals ADD COLUMN IF NOT EXISTS closed_reason TEXT;
-- The SLO its ask named that its params don't, which only places its rows (ApprovalRequest.ask_slo_id).
ALTER TABLE approvals ADD COLUMN IF NOT EXISTS ask_slo_id TEXT;
-- The freeze its ask was about that its params don't name: approved, it lifts that or nothing (ask_freeze_id).
ALTER TABLE approvals ADD COLUMN IF NOT EXISTS ask_freeze_id TEXT;
-- The person who asked through a tool, whom its message names. NULL: nobody did, and it names the agent.
ALTER TABLE approvals ADD COLUMN IF NOT EXISTS asked_by TEXT;
-- Who has the request, as JSON {channel id, or 'in_app': {"missed_at": null | when}} (platform/approval_delivery.py).
-- NULL: saved before requests went to channels, so it stays in the app.
ALTER TABLE approvals ADD COLUMN IF NOT EXISTS handed JSONB;
CREATE INDEX IF NOT EXISTS idx_approvals_tenant_action ON approvals(tenant_id, action_id);
-- Who wrote its words: 'rules' or 'model' (models/explanation.py; Alembic 024).
ALTER TABLE approvals ADD COLUMN IF NOT EXISTS worded_by TEXT;
-- The agent cycle that asked (platform/agent_cycle.py; Alembic 028).
ALTER TABLE approvals ADD COLUMN IF NOT EXISTS cycle_id TEXT;
CREATE INDEX IF NOT EXISTS idx_approvals_cycle ON approvals (tenant_id, cycle_id) WHERE cycle_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS audit_entries (
    id           TEXT PRIMARY KEY,
    tenant_id    TEXT NOT NULL DEFAULT 'default',
    agent_id     TEXT NOT NULL,
    action_type  TEXT NOT NULL,
    description  TEXT NOT NULL DEFAULT '',
    input_data   TEXT NOT NULL DEFAULT '{}',
    output_data  TEXT NOT NULL DEFAULT '{}',
    status       TEXT NOT NULL,
    duration_ms  DOUBLE PRECISION,
    timestamp    TEXT NOT NULL
);
-- The audit log: who acted, where, and how it ended, so it can be filtered.
-- Written with each entry; rows from before are filled once at start (backfill_audit_facts).
ALTER TABLE audit_entries ADD COLUMN IF NOT EXISTS actor_kind TEXT;
ALTER TABLE audit_entries ADD COLUMN IF NOT EXISTS actor TEXT;
ALTER TABLE audit_entries ADD COLUMN IF NOT EXISTS service TEXT;
ALTER TABLE audit_entries ADD COLUMN IF NOT EXISTS operation TEXT;
ALTER TABLE audit_entries ADD COLUMN IF NOT EXISTS outcome TEXT;
ALTER TABLE audit_entries ADD COLUMN IF NOT EXISTS outcome_detail TEXT;
ALTER TABLE audit_entries ADD COLUMN IF NOT EXISTS approved_by TEXT;
CREATE INDEX IF NOT EXISTS idx_audit_tenant_time ON audit_entries (tenant_id, timestamp DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_audit_tenant_service_time ON audit_entries (tenant_id, service, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_audit_facts_missing ON audit_entries (id) WHERE actor_kind IS NULL;
-- The agent cycle that wrote it (platform/agent_cycle.py; Alembic 028).
ALTER TABLE audit_entries ADD COLUMN IF NOT EXISTS cycle_id TEXT;
CREATE INDEX IF NOT EXISTS idx_audit_entries_cycle ON audit_entries (tenant_id, cycle_id) WHERE cycle_id IS NOT NULL;
-- What agents did, newest first, past any run of actions only recorded (record-only).
-- Alembic 010 builds it without blocking writes; this covers a database that doesn't run Alembic.
CREATE INDEX IF NOT EXISTS idx_audit_tenant_time_not_skipped ON audit_entries (tenant_id, timestamp DESC, id DESC)
    WHERE outcome IS NULL OR outcome <> 'skipped';
-- A tenant's accepts of SLO proposals, for linking older ones to their SLO (backfill_proposal_slo_ids).
CREATE INDEX IF NOT EXISTS idx_audit_accept_proposal ON audit_entries (tenant_id, timestamp)
    WHERE action_type = 'accept_slo_proposal';

CREATE TABLE IF NOT EXISTS notification_channels (
    id            TEXT PRIMARY KEY,
    tenant_id     TEXT NOT NULL DEFAULT 'default',
    channel_type  TEXT NOT NULL,
    enabled       INTEGER NOT NULL DEFAULT 1,
    config        TEXT NOT NULL DEFAULT '{}',
    created_at    TEXT NOT NULL
);
-- The last Test: 'delivered' or 'failed', and when (ISO-8601, UTC). Set only by the Test.
ALTER TABLE notification_channels ADD COLUMN IF NOT EXISTS last_test_status TEXT;
ALTER TABLE notification_channels ADD COLUMN IF NOT EXISTS last_test_at TEXT;

CREATE TABLE IF NOT EXISTS notification_history (
    id            TEXT PRIMARY KEY,
    tenant_id     TEXT NOT NULL DEFAULT 'default',
    channel_type  TEXT NOT NULL,
    recipient     TEXT NOT NULL,
    subject       TEXT NOT NULL,
    body          TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT 'sent',
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS metrics_timeseries (
    id SERIAL,
    service_name TEXT NOT NULL,
    tenant_id    TEXT NOT NULL DEFAULT 'default',
    operation_name TEXT NOT NULL,
    metric_name TEXT NOT NULL,
    value DOUBLE PRECISION NOT NULL,
    recorded_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_metrics_ts_lookup
    ON metrics_timeseries(service_name, operation_name, metric_name, recorded_at);

CREATE TABLE IF NOT EXISTS metrics_rollups (
    service_name TEXT NOT NULL,
    tenant_id    TEXT NOT NULL DEFAULT 'default',
    operation_name TEXT NOT NULL,
    metric_name TEXT NOT NULL,
    resolution TEXT NOT NULL,
    bucket_start TEXT NOT NULL,
    min_value DOUBLE PRECISION NOT NULL,
    max_value DOUBLE PRECISION NOT NULL,
    avg_value DOUBLE PRECISION NOT NULL,
    sum_value DOUBLE PRECISION NOT NULL,
    count INTEGER NOT NULL,
    PRIMARY KEY (tenant_id, service_name, operation_name, metric_name, resolution, bucket_start)
);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    task_type TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    params TEXT NOT NULL DEFAULT '{}',
    result TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    completed_at TEXT,
    progress DOUBLE PRECISION NOT NULL DEFAULT 0.0
);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
-- Tasks belong to the tenant that submitted them (they were readable by every tenant).
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS tenant_id TEXT NOT NULL DEFAULT 'default';
CREATE INDEX IF NOT EXISTS idx_tasks_tenant ON tasks(tenant_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_tasks_type ON tasks(task_type);

CREATE TABLE IF NOT EXISTS incident_correlations (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL DEFAULT 'default',
    source_incident_id TEXT NOT NULL,
    target_incident_id TEXT NOT NULL,
    correlation_type TEXT NOT NULL,
    correlation_score DOUBLE PRECISION NOT NULL,
    explanation TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    FOREIGN KEY (source_incident_id) REFERENCES incidents(id),
    FOREIGN KEY (target_incident_id) REFERENCES incidents(id)
);

CREATE INDEX IF NOT EXISTS idx_correlations_source
    ON incident_correlations(source_incident_id);

CREATE INDEX IF NOT EXISTS idx_correlations_target
    ON incident_correlations(target_incident_id);

CREATE TABLE IF NOT EXISTS health_scores (
    id SERIAL,
    service_name TEXT NOT NULL,
    tenant_id    TEXT NOT NULL DEFAULT 'default',
    overall_score DOUBLE PRECISION NOT NULL,
    status TEXT NOT NULL,
    components TEXT NOT NULL DEFAULT '{}',
    computed_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_health_scores_service
    ON health_scores(service_name, computed_at);

CREATE TABLE IF NOT EXISTS ingest_keys (
    id TEXT PRIMARY KEY,
    tenant_id    TEXT NOT NULL DEFAULT 'default',
    name TEXT NOT NULL,
    key_hash TEXT UNIQUE NOT NULL,
    key_prefix TEXT NOT NULL,
    client_name TEXT NOT NULL DEFAULT '',
    environment TEXT NOT NULL DEFAULT '',
    rate_limit_rpm INTEGER NOT NULL DEFAULT 10000,
    created_at TEXT NOT NULL,
    revoked_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_ingest_keys_hash ON ingest_keys(key_hash);
-- The first-run key, encrypted, so admins can see it again until its first span or for
-- 24 h (platform/ingest_keys.py); then both go back to NULL for good.
ALTER TABLE ingest_keys ADD COLUMN IF NOT EXISTS reveal_ciphertext TEXT;
ALTER TABLE ingest_keys ADD COLUMN IF NOT EXISTS reveal_until TIMESTAMPTZ;
-- When ingest last accepted the key (written at most once a minute per ingest process).
ALTER TABLE ingest_keys ADD COLUMN IF NOT EXISTS last_used_at TIMESTAMPTZ;

CREATE TABLE IF NOT EXISTS telemetry_events (
    id TEXT PRIMARY KEY,
    tenant_id    TEXT NOT NULL DEFAULT 'default',
    trace_id TEXT,
    span_id TEXT,
    service_name TEXT NOT NULL,
    event_type TEXT NOT NULL DEFAULT 'log',
    severity TEXT NOT NULL DEFAULT 'INFO',
    body TEXT NOT NULL DEFAULT '',
    attributes TEXT NOT NULL DEFAULT '{}',
    recorded_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_telemetry_events_service ON telemetry_events(service_name);
CREATE INDEX IF NOT EXISTS idx_telemetry_events_ts ON telemetry_events(recorded_at);

CREATE TABLE IF NOT EXISTS error_classifications (
    id TEXT PRIMARY KEY,
    tenant_id    TEXT NOT NULL DEFAULT 'default',
    service_name TEXT NOT NULL,
    error_category TEXT NOT NULL,
    root_exception TEXT,
    is_retryable INTEGER DEFAULT 0,
    dependency TEXT,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    occurrence_count INTEGER DEFAULT 1
);

CREATE INDEX IF NOT EXISTS idx_incidents_status ON incidents(status);
CREATE INDEX IF NOT EXISTS idx_incidents_service ON incidents(service_name);
CREATE INDEX IF NOT EXISTS idx_slos_service ON slos(service_name);
CREATE INDEX IF NOT EXISTS idx_approvals_status ON approvals(status);
CREATE INDEX IF NOT EXISTS idx_audit_agent ON audit_entries(agent_id);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_entries(timestamp);
CREATE INDEX IF NOT EXISTS idx_services_tenant ON services(tenant_id);
CREATE INDEX IF NOT EXISTS idx_slos_tenant ON slos(tenant_id);
CREATE INDEX IF NOT EXISTS idx_incidents_tenant ON incidents(tenant_id);
CREATE INDEX IF NOT EXISTS idx_ingest_keys_tenant ON ingest_keys(tenant_id);

-- Tenant-aware unique constraints (prevent cross-tenant collisions)
CREATE UNIQUE INDEX IF NOT EXISTS uq_services_tenant_name ON services(tenant_id, name);
CREATE UNIQUE INDEX IF NOT EXISTS uq_operations_tenant ON operations(tenant_id, service_name, name);
CREATE UNIQUE INDEX IF NOT EXISTS uq_dependencies_tenant ON dependencies(tenant_id, source, target);
CREATE UNIQUE INDEX IF NOT EXISTS uq_metrics_tenant ON metrics(tenant_id, service_name, operation_name, metric_name);
CREATE UNIQUE INDEX IF NOT EXISTS uq_metrics_rollups_tenant ON metrics_rollups(tenant_id, service_name, operation_name, metric_name, resolution, bucket_start);

-- Missing tenant_id indexes (prevent full table scans)
CREATE INDEX IF NOT EXISTS idx_operations_tenant ON operations(tenant_id);
CREATE INDEX IF NOT EXISTS idx_dependencies_tenant ON dependencies(tenant_id);
CREATE INDEX IF NOT EXISTS idx_metrics_tenant ON metrics(tenant_id);
CREATE INDEX IF NOT EXISTS idx_approvals_tenant ON approvals(tenant_id);
CREATE INDEX IF NOT EXISTS idx_audit_tenant ON audit_entries(tenant_id);
CREATE INDEX IF NOT EXISTS idx_notif_channels_tenant ON notification_channels(tenant_id);
CREATE INDEX IF NOT EXISTS idx_notif_history_tenant ON notification_history(tenant_id);
CREATE INDEX IF NOT EXISTS idx_metrics_ts_tenant ON metrics_timeseries(tenant_id);
CREATE INDEX IF NOT EXISTS idx_rollups_tenant ON metrics_rollups(tenant_id);
CREATE INDEX IF NOT EXISTS idx_health_tenant ON health_scores(tenant_id);
CREATE INDEX IF NOT EXISTS idx_telemetry_tenant ON telemetry_events(tenant_id);
CREATE INDEX IF NOT EXISTS idx_errors_tenant ON error_classifications(tenant_id);

CREATE TABLE IF NOT EXISTS alert_rules (
    id              TEXT PRIMARY KEY,
    tenant_id       TEXT NOT NULL DEFAULT 'default',
    service_name    TEXT NOT NULL,
    operation_name  TEXT NOT NULL,
    metric_name     TEXT NOT NULL,
    condition       TEXT NOT NULL DEFAULT 'gt',
    threshold       DOUBLE PRECISION NOT NULL,
    window_minutes  INTEGER NOT NULL DEFAULT 5,
    severity        TEXT NOT NULL DEFAULT 'medium',
    enabled         INTEGER NOT NULL DEFAULT 1,
    silenced_at     TEXT,
    silence_reason  TEXT,
    created_by      TEXT NOT NULL DEFAULT 'agent',
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_alert_rules_tenant ON alert_rules(tenant_id);
CREATE INDEX IF NOT EXISTS idx_alert_rules_service ON alert_rules(tenant_id, service_name);
CREATE INDEX IF NOT EXISTS idx_alert_rules_enabled ON alert_rules(tenant_id, enabled);
CREATE UNIQUE INDEX IF NOT EXISTS uq_alert_rules_metric ON alert_rules(tenant_id, service_name, operation_name, metric_name);
-- When a silence ends (NULL with silenced_at set: no end), how long the condition must hold before the rule
-- fires (0: at once, as before), and the value a firing rule must get back past to clear (NULL: the threshold).
ALTER TABLE alert_rules ADD COLUMN IF NOT EXISTS silenced_until TEXT;
ALTER TABLE alert_rules ADD COLUMN IF NOT EXISTS for_minutes INTEGER NOT NULL DEFAULT 0;
ALTER TABLE alert_rules ADD COLUMN IF NOT EXISTS clear_threshold DOUBLE PRECISION;

CREATE TABLE IF NOT EXISTS spans (
    id              TEXT PRIMARY KEY,
    tenant_id       TEXT NOT NULL DEFAULT 'default',
    trace_id        TEXT NOT NULL,
    parent_span_id  TEXT,
    service_name    TEXT NOT NULL,
    operation_name  TEXT NOT NULL DEFAULT '',
    span_kind       TEXT NOT NULL DEFAULT 'INTERNAL',
    status_code     INTEGER NOT NULL DEFAULT 0,
    start_time      TEXT NOT NULL,
    end_time        TEXT NOT NULL,
    duration_ms     DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    attributes      TEXT NOT NULL DEFAULT '{}',
    events          TEXT NOT NULL DEFAULT '[]',
    recorded_at     TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_spans_trace ON spans(trace_id);
CREATE INDEX IF NOT EXISTS idx_spans_tenant ON spans(tenant_id);
CREATE INDEX IF NOT EXISTS idx_spans_service ON spans(tenant_id, service_name);
CREATE INDEX IF NOT EXISTS idx_spans_time ON spans(tenant_id, recorded_at);
CREATE INDEX IF NOT EXISTS idx_spans_parent ON spans(parent_span_id);

-- Telemetry store: the error decided
-- at ingest, the sampling weight, the status message and resource attributes.
-- NULL on rows written before; readers fall back (status_code = 2, weight 1).
-- The SLI index is built in the background (CONCURRENTLY), not here.
ALTER TABLE spans ADD COLUMN IF NOT EXISTS is_error BOOLEAN;
ALTER TABLE spans ADD COLUMN IF NOT EXISTS sample_weight DOUBLE PRECISION;
ALTER TABLE spans ADD COLUMN IF NOT EXISTS status_message TEXT;
ALTER TABLE spans ADD COLUMN IF NOT EXISTS resource_attributes TEXT NOT NULL DEFAULT '{}';
ALTER TABLE telemetry_events ADD COLUMN IF NOT EXISTS severity_number INTEGER;
ALTER TABLE telemetry_events ADD COLUMN IF NOT EXISTS resource_attributes TEXT NOT NULL DEFAULT '{}';

-- k8s metric points: data points on a resource that names a k8s object, of any metric when it has no
-- service.name and of a k8s.* or container.* gauge or sum when it has one (the telemetry store's k8s.py), as the
-- OTel Collector's k8s_cluster and kubeletstats receivers send them. Ids as
-- telemetry_events' (with a dedup token, a resent batch gets the same ids); times as ISO text. service_name is
-- the resource's service.name as the service's own points store it ('' for none): that service's metric series
-- and latest values read its points too, through the partial index on it. Alembic 030.
CREATE TABLE IF NOT EXISTS k8s_metric_points (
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
);
CREATE INDEX IF NOT EXISTS idx_k8s_metric_points_time ON k8s_metric_points(tenant_id, recorded_at);
CREATE INDEX IF NOT EXISTS idx_k8s_metric_points_namespace ON k8s_metric_points(tenant_id, namespace, recorded_at);
CREATE INDEX IF NOT EXISTS idx_k8s_metric_points_service
    ON k8s_metric_points(tenant_id, service_name, metric_name, recorded_at) WHERE service_name <> '';

-- k8s events: one row an observation of a k8s Event, written by log ingest beside the log record it came
-- from (the telemetry store's k8s.py). Ids as telemetry_events'; times as ISO text: recorded_at the
-- observation's, first_seen_at when the event first happened as k8s reports it (else the observation's).
-- Alembic 031.
CREATE TABLE IF NOT EXISTS k8s_events (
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
);
CREATE INDEX IF NOT EXISTS idx_k8s_events_time ON k8s_events(tenant_id, recorded_at);
-- The codes of the fixed phrases Kubernetes wrote in each event's message (the telemetry store's k8s.py), sorted
-- and joined by ","; '' for none. No text of the message. Alembic 032.
ALTER TABLE k8s_events ADD COLUMN IF NOT EXISTS detail_codes TEXT NOT NULL DEFAULT '';

CREATE TABLE IF NOT EXISTS llm_usage (
    id              TEXT PRIMARY KEY,
    tenant_id       TEXT NOT NULL DEFAULT 'default',
    agent_id        TEXT NOT NULL DEFAULT '',
    action_type     TEXT NOT NULL DEFAULT '',
    model           TEXT NOT NULL,
    provider        TEXT NOT NULL,
    input_tokens    INTEGER NOT NULL DEFAULT 0,
    output_tokens   INTEGER NOT NULL DEFAULT 0,
    total_tokens    INTEGER NOT NULL DEFAULT 0,
    cost_usd        DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    latency_ms      DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    success         INTEGER NOT NULL DEFAULT 1,
    created_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_llm_usage_tenant ON llm_usage(tenant_id);
CREATE INDEX IF NOT EXISTS idx_llm_usage_agent ON llm_usage(tenant_id, agent_id);
CREATE INDEX IF NOT EXISTS idx_llm_usage_time ON llm_usage(tenant_id, created_at);
CREATE INDEX IF NOT EXISTS idx_llm_usage_model ON llm_usage(tenant_id, model);
-- The agent cycle that made the call (platform/agent_cycle.py; Alembic 028).
ALTER TABLE llm_usage ADD COLUMN IF NOT EXISTS cycle_id TEXT;
CREATE INDEX IF NOT EXISTS idx_llm_usage_cycle ON llm_usage (tenant_id, cycle_id) WHERE cycle_id IS NOT NULL;

-- Ingest usage — durable per-tenant ingestion counters (daily aggregates)
CREATE TABLE IF NOT EXISTS ingest_usage (
    tenant_id   TEXT NOT NULL,
    signal_type TEXT NOT NULL,
    day         TEXT NOT NULL,
    count       BIGINT NOT NULL DEFAULT 0,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (tenant_id, signal_type, day)
);
CREATE INDEX IF NOT EXISTS idx_ingest_usage_tenant_day ON ingest_usage(tenant_id, day);
CREATE INDEX IF NOT EXISTS idx_ingest_usage_day ON ingest_usage(day);

-- Tenant-aware incident indexes (composite for common query patterns)
CREATE INDEX IF NOT EXISTS idx_incidents_tenant_status ON incidents(tenant_id, status);
CREATE INDEX IF NOT EXISTS idx_incidents_tenant_service ON incidents(tenant_id, service_name);
CREATE INDEX IF NOT EXISTS idx_incidents_tenant_detected ON incidents(tenant_id, detected_at DESC);
CREATE INDEX IF NOT EXISTS idx_incidents_tenant_severity ON incidents(tenant_id, severity);
CREATE INDEX IF NOT EXISTS idx_incident_events_tenant_incident ON incident_events(tenant_id, incident_id);
CREATE INDEX IF NOT EXISTS idx_correlations_tenant_source ON incident_correlations(tenant_id, source_incident_id);
CREATE INDEX IF NOT EXISTS idx_correlations_tenant_target ON incident_correlations(tenant_id, target_incident_id);

CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    username TEXT UNIQUE NOT NULL,
    email TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'viewer',
    tenant_id TEXT NOT NULL DEFAULT 'default',
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);
-- Login tokens carry it as "ver"; a password change or reset raises it, ending the sign-ins made before.
ALTER TABLE users ADD COLUMN IF NOT EXISTS token_version INTEGER NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS api_keys (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    key_hash TEXT UNIQUE NOT NULL,
    key_prefix TEXT NOT NULL,
    user_id TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'viewer',
    created_at TEXT NOT NULL,
    last_used TEXT,
    FOREIGN KEY (user_id) REFERENCES users(id)
);

CREATE TABLE IF NOT EXISTS llm_killswitch (
    id INTEGER PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    disabled BOOLEAN NOT NULL DEFAULT FALSE,
    reason TEXT NOT NULL DEFAULT '',
    disabled_at TIMESTAMPTZ,
    enabled_at TIMESTAMPTZ
);
INSERT INTO llm_killswitch (id) VALUES (1) ON CONFLICT DO NOTHING;
-- Why it tripped (invalid_key, quota, ...; reason holds its plain sentence) and
-- when the outage started. disabled_at is the last failed try.
ALTER TABLE llm_killswitch ADD COLUMN IF NOT EXISTS reason_code TEXT;
ALTER TABLE llm_killswitch ADD COLUMN IF NOT EXISTS first_failed_at TIMESTAMPTZ;

-- Install-wide secrets generated on first start (e.g. the JWT signing secret
-- when JWT_SECRET_KEY isn't set). Not tenant data.
CREATE TABLE IF NOT EXISTS platform_secrets (
    name TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS llm_settings (
    id INTEGER PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    provider TEXT NOT NULL DEFAULT 'anthropic',
    model TEXT NOT NULL DEFAULT '',
    api_key_encrypted TEXT NOT NULL DEFAULT '',
    fallback_provider TEXT NOT NULL DEFAULT '',
    background_agents_enabled BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
INSERT INTO llm_settings (id) VALUES (1) ON CONFLICT DO NOTHING;
-- Idempotent column add for pre-existing deployments. ALTER TABLE ... ADD
-- COLUMN IF NOT EXISTS is a no-op when the column is already present, so this
-- is safe to re-run. Default is TRUE to preserve existing behaviour — the
-- toggle exists for operators who want to silence the background agents' LLM
-- calls during testing or when quota is tight.
ALTER TABLE llm_settings
    ADD COLUMN IF NOT EXISTS background_agents_enabled BOOLEAN NOT NULL DEFAULT TRUE;
-- OpenAI-compatible server URL (Ollama, vLLM, LM Studio); '' = api.openai.com.
ALTER TABLE llm_settings
    ADD COLUMN IF NOT EXISTS base_url TEXT NOT NULL DEFAULT '';
-- A gateway for the anthropic provider; '' = api.anthropic.com. Its own column, so a
-- base_url chosen for another provider's key is never read for this one's.
ALTER TABLE llm_settings
    ADD COLUMN IF NOT EXISTS anthropic_base_url TEXT NOT NULL DEFAULT '';

-- Each tenant's desired state for each agent: the API writes it, the scheduler
-- reads it every tick. A missing row means the agent's built-in defaults.
CREATE TABLE IF NOT EXISTS agent_settings (
    tenant_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    policy TEXT NOT NULL DEFAULT 'require-approval',  -- require-approval | auto-approve | disabled
    loop_interval_seconds INTEGER NOT NULL DEFAULT 30,
    params JSONB NOT NULL DEFAULT '{}',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_by TEXT,
    PRIMARY KEY (tenant_id, agent_id)
);

-- What each agent learns and keeps between cycles: one row per key, per tenant.
-- Agents read their keys in process and write through (agents/memory.py).
CREATE TABLE IF NOT EXISTS agent_memory (
    tenant_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    key TEXT NOT NULL,
    value JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, agent_id, key)
);

-- Deploy freezes: a safety gate, so rows with history rather than an agent
-- memory key. At most one active (not lifted) freeze per service.
CREATE TABLE IF NOT EXISTS deploy_freezes (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    service_name TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    started_by TEXT NOT NULL,
    lifted_at TIMESTAMPTZ,
    lifted_by TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_deploy_freezes_active
    ON deploy_freezes (tenant_id, service_name) WHERE lifted_at IS NULL;
-- Which set each SLO of the service counted when the Error Budget agent raised it, as JSON
-- {slo_id: 'served' | 'all'}. NULL: raised before that rule, or by a person, measured over every span.
ALTER TABLE deploy_freezes ADD COLUMN IF NOT EXISTS sli_sets TEXT;
CREATE INDEX IF NOT EXISTS idx_deploy_freezes_tenant ON deploy_freezes (tenant_id, started_at DESC);

-- Deploys: posted by a pipeline (source 'api'), or noticed at ingest when a
-- service runs a version it hadn't before ('detected' from spans' service.version,
-- 'log' from an AgentTel deploy log). Each publishes deploy.detected to the agents.
CREATE TABLE IF NOT EXISTS deployments (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    service TEXT NOT NULL,
    version TEXT NOT NULL,
    previous_version TEXT,
    environment TEXT,
    deployed_at TIMESTAMPTZ NOT NULL,
    source TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_deployments_tenant_service
    ON deployments (tenant_id, service, deployed_at);
CREATE INDEX IF NOT EXISTS idx_deployments_tenant_time ON deployments (tenant_id, deployed_at);
-- A version noticed in telemetry is recorded once per service, however many ingest
-- processes notice it; a pipeline may post the same version again.
CREATE UNIQUE INDEX IF NOT EXISTS uq_deployments_noticed
    ON deployments (tenant_id, service, version) WHERE source <> 'api';

-- SLO correction windows: time ranges an SLO's budget leaves out.
CREATE TABLE IF NOT EXISTS slo_correction_windows (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    slo_id TEXT NOT NULL,
    start_at TIMESTAMPTZ NOT NULL,
    end_at TIMESTAMPTZ NOT NULL,
    reason TEXT NOT NULL,
    created_by TEXT NOT NULL DEFAULT 'manual',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_correction_windows_slo
    ON slo_correction_windows (tenant_id, slo_id, start_at);

-- In-app inbox (the bell): what each notification is about, and who has read it.
ALTER TABLE notification_history ADD COLUMN IF NOT EXISTS event_type TEXT NOT NULL DEFAULT 'system';
ALTER TABLE notification_history ADD COLUMN IF NOT EXISTS severity TEXT NOT NULL DEFAULT 'info';
ALTER TABLE notification_history ADD COLUMN IF NOT EXISTS link TEXT NOT NULL DEFAULT '';
ALTER TABLE notification_history ADD COLUMN IF NOT EXISTS note TEXT;
CREATE INDEX IF NOT EXISTS idx_notif_history_inbox
    ON notification_history (tenant_id, channel_type, created_at DESC);
-- Read state is per user: one teammate reading a notification doesn't clear it for the others.
CREATE TABLE IF NOT EXISTS notification_reads (
    tenant_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    notification_id TEXT NOT NULL,
    read_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, user_id, notification_id)
);
-- "Not now" on a proposal snoozes it until this time.
ALTER TABLE slo_proposals ADD COLUMN IF NOT EXISTS snoozed_until TIMESTAMPTZ;
-- What a proposal rests on, refreshed by the SLO agent's daily re-check: hours of data
-- (provisional under a day), the share of past hours within the target, and its risk.
ALTER TABLE slo_proposals ADD COLUMN IF NOT EXISTS provisional BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE slo_proposals ADD COLUMN IF NOT EXISTS data_hours DOUBLE PRECISION NOT NULL DEFAULT 0;
ALTER TABLE slo_proposals ADD COLUMN IF NOT EXISTS rechecked_at TIMESTAMPTZ;
ALTER TABLE slo_proposals ADD COLUMN IF NOT EXISTS previous_target DOUBLE PRECISION;
ALTER TABLE slo_proposals ADD COLUMN IF NOT EXISTS risk TEXT NOT NULL DEFAULT 'risky';
ALTER TABLE slo_proposals ADD COLUMN IF NOT EXISTS met_pct DOUBLE PRECISION;
-- A person edited the target: the re-check keeps it and refreshes only the evidence.
ALTER TABLE slo_proposals ADD COLUMN IF NOT EXISTS target_edited BOOLEAN NOT NULL DEFAULT FALSE;
-- Who last changed a proposal's status and when: a username, or 'agent' (Decisions → History).
ALTER TABLE slo_proposals ADD COLUMN IF NOT EXISTS decided_by TEXT;
ALTER TABLE slo_proposals ADD COLUMN IF NOT EXISTS decided_at TIMESTAMPTZ;
-- Why it closed without a person deciding on it (status expired): "SLO removed".
ALTER TABLE slo_proposals ADD COLUMN IF NOT EXISTS closed_reason TEXT;
-- The SLO a proposal's accept created; older accepts are filled once at start from the
-- audit log or their one matching SLO, and '' marks one with neither (backfill_proposal_slo_ids).
ALTER TABLE slo_proposals ADD COLUMN IF NOT EXISTS slo_id TEXT;
-- A latency SLO's objective: the share of requests under its target. Existing rows get 99%.
ALTER TABLE slos ADD COLUMN IF NOT EXISTS latency_objective DOUBLE PRECISION NOT NULL DEFAULT 0.99;
-- A budget as counts: its window's bad requests and requests, and the bad ones its objective allows.
ALTER TABLE slo_budgets ADD COLUMN IF NOT EXISTS bad DOUBLE PRECISION;
ALTER TABLE slo_budgets ADD COLUMN IF NOT EXISTS total DOUBLE PRECISION;
ALTER TABLE slo_budgets ADD COLUMN IF NOT EXISTS allowed_bad DOUBLE PRECISION;
-- A latency proposal: its objective, and the share of requests under its threshold over the
-- days it was read from, refreshed by the SLO agent's daily re-check.
ALTER TABLE slo_proposals ADD COLUMN IF NOT EXISTS latency_objective DOUBLE PRECISION NOT NULL DEFAULT 0.99;
ALTER TABLE slo_proposals ADD COLUMN IF NOT EXISTS observed_share DOUBLE PRECISION;
ALTER TABLE slo_proposals ADD COLUMN IF NOT EXISTS observed_share_from TIMESTAMPTZ;
ALTER TABLE slo_proposals ADD COLUMN IF NOT EXISTS observed_share_days INTEGER;
-- A target the model proposed: the agent's own on the same data, which the re-check holds it to until
-- the data move. NULL on the agent's own proposals, and on those saved before it.
ALTER TABLE slo_proposals ADD COLUMN IF NOT EXISTS agent_target DOUBLE PRECISION;
-- Who wrote its reasoning: 'rules' or 'model' (models/explanation.py; Alembic 024).
ALTER TABLE slo_proposals ADD COLUMN IF NOT EXISTS worded_by TEXT;
-- Each change of an alert, one row per tenant, source, alert, change and channel (Alembic 029;
-- repositories/alert_history.py). channel '' is the change itself.
CREATE TABLE IF NOT EXISTS alert_history (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    source TEXT NOT NULL,
    alert_key TEXT NOT NULL,
    change TEXT NOT NULL,
    channel TEXT NOT NULL DEFAULT '',
    service TEXT NOT NULL DEFAULT '',
    severity TEXT NOT NULL DEFAULT '',
    details JSONB NOT NULL DEFAULT '{}',
    cycle_id TEXT,
    changed_at TIMESTAMPTZ NOT NULL,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_alert_history_change
    ON alert_history (tenant_id, source, alert_key, change, channel);
CREATE INDEX IF NOT EXISTS idx_alert_history_tenant_time ON alert_history (tenant_id, changed_at DESC);
""" + USERS_EMAIL_INDEX


# Postgres advisory locks, so workers starting together take turns.
# Any process applying AgentTel DDL takes SCHEMA_LOCK_KEY first.
SCHEMA_LOCK_KEY = 7264801
# Creating the quickstart ingest key (platform/ingest_keys.py).
QUICKSTART_KEY_LOCK_KEY = 7264802
# Importing the old agent memory JSON files (agents/memory.py).
AGENT_MEMORY_IMPORT_LOCK_KEY = 7264803
# Creating a named ingest key once per tenant (the first-app key), with the
# tenant and name hashed into the lock's second key.
NAMED_INGEST_KEY_LOCK_KEY = 7264804
# Creating a user, and a signed-up user's team (auth/storage.py), one at a time:
# what was checked as free stays free until the insert. Held for the transaction.
USERS_LOCK_KEY = 7264805


@asynccontextmanager
async def advisory_lock(conn: Any, key: int) -> AsyncIterator[None]:
    """Hold Postgres advisory lock ``key`` on ``conn`` for the block."""
    await conn.execute("SELECT pg_advisory_lock($1)", key)
    try:
        yield
    finally:
        await conn.execute("SELECT pg_advisory_unlock($1)", key)


class PostgresStorage(StorageBackend):
    """PostgreSQL storage backend: the control plane (telemetry is in the telemetry store).

    Uses asyncpg connection pool for async access.  Delegates to
    repository classes through AsyncpgPoolWrapper.
    """

    def __init__(self, database_url: str, min_size: int = 5, max_size: int = 20) -> None:
        self._database_url = database_url
        self._min_size = min_size
        self._max_size = max_size
        self._pool: Any = None
        self._db: AsyncpgPoolWrapper | None = None

        # Repositories
        self._services = ServiceRepository()
        self._slos = SloRepository()
        self._incidents = IncidentRepository()
        self._approvals = ApprovalRepository()
        self._audit = AuditRepository()
        self._metrics = MetricsRepository()
        self._notifications = NotificationRepository()
        self._health = HealthRepository()
        self._alert_rules = AlertRuleRepository()
        self._llm_usage = LLMUsageRepository()
        self._ingest_usage = IngestUsageRepository()
        self._agent_settings = AgentSettingsRepository()
        self._agent_memory = AgentMemoryRepository()
        self._deploy_freezes = DeployFreezeRepository()
        self._deployments = DeploymentRepository()
        self._correction_windows = CorrectionWindowRepository()
        self._alert_history = AlertHistoryRepository()

    @property
    def db(self) -> AsyncpgPoolWrapper:
        if self._db is None:
            raise RuntimeError("Storage not initialized -- call initialize() first")
        return self._db

    @property
    def pool(self) -> Any:
        """The raw asyncpg pool, for the Postgres telemetry store; None before initialize()."""
        return self._pool

    async def initialize(self, *, schema: bool = True) -> None:
        import asyncpg

        self._pool = await asyncpg.create_pool(
            self._database_url,
            min_size=self._min_size,
            max_size=self._max_size,
        )
        self._db = AsyncpgPoolWrapper(self._pool)
        if not schema:  # ingest and api roles start after the worker applied it
            logger.info("PostgreSQL storage connected (pool %d-%d)", self._min_size, self._max_size)
            return

        # Create schema. Every worker runs this at startup; the advisory lock
        # makes them take turns instead of racing (and deadlocking) on the DDL.
        async with self._pool.acquire() as conn, advisory_lock(conn, SCHEMA_LOCK_KEY):
            await conn.execute(_PG_SCHEMA)
        await self.backfill_audit_facts()
        await self.backfill_proposal_slo_ids()

        logger.info("PostgreSQL storage initialized (pool %d-%d)", self._min_size, self._max_size)

    async def backfill_audit_facts(self) -> None:
        """Fill the audit facts of rows written before those columns (every tenant's,
        each from its own data). Rows still unfilled are derived on read, so a
        failure here is logged, not fatal."""
        try:
            filled = await self._audit.backfill_facts(self.db)
        except Exception:
            logger.warning("Filling the audit facts of older entries failed", exc_info=True)
            return
        if filled:
            logger.info("Filled the audit facts of %d older entries", filled)

    async def backfill_proposal_slo_ids(self) -> None:
        """Link proposals accepted before slo_id existed to the SLO their accept created,
        from the audit log (every tenant's, each within its own). Unlinked proposals just
        show no SLO, so a failure here is logged, not fatal."""
        try:
            filled = await self._slos.backfill_proposal_slo_ids(self.db)
        except Exception:
            logger.warning("Linking older accepted SLO proposals to their SLOs failed", exc_info=True)
            return
        if filled:
            logger.info("Linked %d older accepted SLO proposals to their SLOs", filled)

    async def apply_schema(self, ddl: str) -> None:
        """Apply additional idempotent DDL (plugin tables) after the core schema."""
        async with self._pool.acquire() as conn, advisory_lock(conn, SCHEMA_LOCK_KEY):
            await conn.execute(ddl)

    async def close(self) -> None:
        if self._pool:
            await self._pool.close()
            self._pool = None
            self._db = None
        logger.info("PostgreSQL storage closed")

    async def commit(self) -> None:
        # asyncpg auto-commits; no-op here
        pass

    async def ensure_default_tenant(self) -> None:
        """Ensure the 'default' tenant exists. Idempotent."""
        from datetime import datetime, timezone

        now = datetime.now(timezone.utc).isoformat()
        await self.db.execute(
            """INSERT INTO tenants (id, name, slug, is_active, created_at)
               VALUES (?, ?, ?, 1, ?)
               ON CONFLICT (id) DO NOTHING""",
            ("default", "Default", "default", now),
        )
        await self.db.commit()
        logger.info("Default tenant ensured")

    # ------------------------------------------------------------------
    # Services
    # ------------------------------------------------------------------

    async def save_service(self, service: Service) -> None:
        return await self._services.save_service(self.db, get_tenant_id(), service)

    async def get_service(self, name: str) -> Service | None:
        return await self._services.get_service(self.db, get_tenant_id(), name)

    async def save_measured_dependencies(
        self, edges: Sequence[ServiceEdge], *, measured_at: datetime, window_seconds: float,
    ) -> None:
        return await self._services.save_measured_dependencies(
            self.db, get_tenant_id(), edges, measured_at=measured_at, window_seconds=window_seconds,
        )

    async def list_services(
        self,
        *,
        tier: str | None = None,
        search: str | None = None,
        limit: int | None = None,
        offset: int = 0,
        sort_by: str | None = None,
        sort_order: str = "desc",
    ) -> list[Service]:
        return await self._services.list_services(
            self.db, get_tenant_id(), tier=tier, search=search, limit=limit,
            offset=offset, sort_by=sort_by, sort_order=sort_order,
        )

    async def count_services(self, *, tier: str | None = None, search: str | None = None) -> int:
        return await self._services.count_services(self.db, get_tenant_id(), tier=tier, search=search)

    async def record_service_statuses(self, statuses: Mapping[str, str], at: datetime) -> list[str]:
        return await self._services.record_service_statuses(self.db, get_tenant_id(), statuses, at)

    async def service_sightings(self) -> ServiceSightings:
        return await self._services.service_sightings(self.db, get_tenant_id())

    # ------------------------------------------------------------------
    # Operations
    # ------------------------------------------------------------------

    async def save_operation(self, operation: Operation) -> None:
        return await self._services.save_operation(self.db, get_tenant_id(), operation)

    async def get_operations(self, service_name: str) -> list[Operation]:
        return await self._services.get_operations(self.db, get_tenant_id(), service_name)

    async def list_operations(self) -> list[Operation]:
        return await self._services.list_operations(self.db, get_tenant_id())

    # ------------------------------------------------------------------
    # Metrics (current snapshots)
    # ------------------------------------------------------------------

    async def record_metrics(
        self, service_name: str, operation_name: str, metrics: dict[str, float],
    ) -> None:
        return await self._metrics.record_metrics(self.db, get_tenant_id(), service_name, operation_name, metrics)

    async def get_metrics(
        self, service_name: str, operation_name: str,
    ) -> dict[str, float] | None:
        return await self._metrics.get_metrics(self.db, get_tenant_id(), service_name, operation_name)

    async def get_metrics_batch(
        self, pairs: list[tuple[str, str]],
    ) -> dict[tuple[str, str], dict[str, float]]:
        return await self._metrics.get_metrics_batch(self.db, get_tenant_id(), pairs)

    async def record_metrics_batch(
        self, rows: list[tuple[str, str, str, float, str]],
    ) -> int:
        return await self._metrics.record_metrics_batch(self.db, get_tenant_id(), rows)

    # ------------------------------------------------------------------
    # Metrics Timeseries
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # SLOs
    # ------------------------------------------------------------------

    async def save_slo(self, slo: SloDefinition) -> None:
        return await self._slos.save_slo(self.db, get_tenant_id(), slo)

    async def get_slo(self, slo_id: str) -> SloDefinition | None:
        return await self._slos.get_slo(self.db, get_tenant_id(), slo_id)

    async def get_removed_slo(self, slo_id: str) -> RemovedSlo | None:
        return await self._slos.get_removed_slo(self.db, get_tenant_id(), slo_id)

    async def list_removed_slos(self) -> list[RemovedSlo]:
        return await self._slos.list_removed_slos(self.db, get_tenant_id())

    async def remove_slo(self, slo_id: str, removed_by: str, audit: AuditEntry) -> SloRemoval | None:
        tenant_id = get_tenant_id()
        async with self.db.transaction() as tx:
            slo = await self._slos.mark_slo_removed(tx, tenant_id, slo_id, removed_by)
            if slo is None:
                return None
            proposals = await self._slos.expire_waiting_proposals(tx, tenant_id, slo)
            approvals = await self._approvals.expire_for_removed_slo(tx, tenant_id, slo, slo.removed_at)
            audit.output_data = {
                **audit.output_data,
                "removed_at": slo.removed_at.isoformat(),
                "closed_reason": SLO_REMOVED_REASON,
                "expired_proposals": proposals,
                "expired_approvals": [a.id for a in approvals],
            }
            await self._audit.save_audit_entry(tx, tenant_id, audit)
        return SloRemoval(slo=slo, expired_approvals=approvals, expired_proposals=proposals)

    async def update_slo(
        self, slo_id: str, fields: dict[str, Any]
    ) -> SloDefinition | None:
        return await self._slos.update_slo(self.db, get_tenant_id(), slo_id, fields)

    async def list_slos(
        self, service_name: str | None = None, *,
        slo_type: str | None = None, limit: int | None = None,
        offset: int = 0, sort_by: str | None = None, sort_order: str = "desc",
        removed_after: datetime | None = None,
    ) -> list[SloDefinition]:
        return await self._slos.list_slos(
            self.db, get_tenant_id(), service_name, slo_type=slo_type, limit=limit,
            offset=offset, sort_by=sort_by, sort_order=sort_order, removed_after=removed_after,
        )

    async def count_slos(
        self, *, service_name: str | None = None, slo_type: str | None = None,
        search: str | None = None,
    ) -> int:
        return await self._slos.count_slos(
            self.db, get_tenant_id(),
            service_name=service_name, slo_type=slo_type, search=search,
        )

    async def list_slos_with_budgets(
        self, *, service_name: str | None = None, slo_type: str | None = None,
        search: str | None = None, limit: int | None = None, offset: int = 0,
        sort_by: str | None = None, sort_order: str = "desc",
    ) -> list[dict]:
        return await self._slos.list_slos_with_budgets(
            self.db, get_tenant_id(),
            service_name=service_name, slo_type=slo_type, search=search,
            limit=limit, offset=offset, sort_by=sort_by, sort_order=sort_order,
        )

    async def count_slos_by_burn_status(
        self, *, service_name: str | None = None, slo_type: str | None = None,
        search: str | None = None,
    ) -> dict[str, int]:
        return await self._slos.count_slos_by_burn_status(
            self.db, get_tenant_id(),
            service_name=service_name, slo_type=slo_type, search=search,
        )

    # SLO Budgets
    async def save_slo_budget(self, budget: SloBudget) -> None:
        return await self._slos.save_slo_budget(self.db, get_tenant_id(), budget)

    async def mark_slo_budgets_stale(self, slo_ids: Sequence[str], at: datetime) -> None:
        return await self._slos.mark_slo_budgets_stale(self.db, get_tenant_id(), slo_ids, at)

    async def get_slo_budget(self, slo_id: str) -> SloBudget | None:
        return await self._slos.get_slo_budget(self.db, get_tenant_id(), slo_id)

    async def get_all_slo_budgets(self) -> dict[str, SloBudget]:
        return await self._slos.get_all_slo_budgets(self.db, get_tenant_id())

    # SLO Proposals
    async def save_slo_proposal(self, proposal: SloProposal) -> None:
        return await self._slos.save_slo_proposal(self.db, get_tenant_id(), proposal)

    async def accept_slo_proposal(
        self,
        proposal: SloProposal,
        slo: SloDefinition | None = None,
        audit: AuditEntry | None = None,
    ) -> bool:
        tenant_id = get_tenant_id()
        async with self.db.transaction() as tx:
            if not await self._slos.claim_slo_proposal(tx, tenant_id, proposal):
                return False
            if slo is not None:
                await self._slos.save_slo(tx, tenant_id, slo)
            if audit is not None:
                await self._audit.save_audit_entry(tx, tenant_id, audit)
        return True

    async def list_slo_proposals(
        self, status: str | None = None, *, limit: int | None = None,
        offset: int = 0, sort_by: str | None = None, sort_order: str = "desc",
    ) -> list[SloProposal]:
        return await self._slos.list_slo_proposals(
            self.db, get_tenant_id(), status, limit=limit, offset=offset,
            sort_by=sort_by, sort_order=sort_order,
        )

    async def count_slo_proposals(self, *, status: str | None = None) -> int:
        return await self._slos.count_slo_proposals(self.db, get_tenant_id(), status=status)

    async def get_slo_proposal(self, proposal_id: str) -> SloProposal | None:
        return await self._slos.get_slo_proposal(self.db, get_tenant_id(), proposal_id)

    async def expire_freeze_requests(self, services: Sequence[str], reason: str, at: datetime) -> list[ApprovalRequest]:
        return await self._approvals.expire_freeze_requests(self.db, get_tenant_id(), services, reason, at)

    async def expire_external_calls(
        self, reason: str, at: datetime, *, server: str | None = None, asked_before: datetime | None = None,
    ) -> list[ApprovalRequest]:
        return await self._approvals.expire_external_calls(
            self.db, get_tenant_id(), reason, at, server=server, asked_before=asked_before,
        )

    async def expire_lift_requests(self, approval_ids: Sequence[str], reason: str, at: datetime) -> list[ApprovalRequest]:
        return await self._approvals.expire_lift_requests(self.db, get_tenant_id(), approval_ids, reason, at)

    async def get_slo_coverage_map(self) -> list[dict]:
        return await self._slos.get_slo_coverage_map(self.db, get_tenant_id())

    # ------------------------------------------------------------------
    # Incidents
    # ------------------------------------------------------------------

    async def save_incident(self, incident: Incident) -> None:
        return await self._incidents.save_incident(self.db, get_tenant_id(), incident)

    async def append_incident_event(self, incident_id: str, event: IncidentEvent) -> bool:
        return await self._incidents.append_incident_event(self.db, get_tenant_id(), incident_id, event)

    async def update_incident_state(
        self,
        incident_id: str,
        *,
        expected_status: str,
        status: str | None = None,
        severity: Severity | str | None = None,
        resolved_at: datetime | None | Unchanged = UNCHANGED,
        context: IncidentContext | None = None,
        slo_impact: dict[str, float] | None = None,
        raise_severity_only: bool = False,
    ) -> bool:
        return await self._incidents.update_incident_state(
            self.db, get_tenant_id(), incident_id,
            expected_status=expected_status, status=status, severity=severity,
            resolved_at=resolved_at, context=context, slo_impact=slo_impact,
            raise_severity_only=raise_severity_only,
        )

    async def get_incident(self, incident_id: str) -> Incident | None:
        return await self._incidents.get_incident(self.db, get_tenant_id(), incident_id)

    async def list_incidents(
        self, status: str | None = None, *,
        severity: str | None = None, service_name: str | None = None,
        limit: int | None = None, offset: int = 0,
        sort_by: str | None = None, sort_order: str = "desc",
    ) -> list[Incident]:
        return await self._incidents.list_incidents(
            self.db, get_tenant_id(), status, severity=severity, service_name=service_name,
            limit=limit, offset=offset, sort_by=sort_by, sort_order=sort_order,
        )

    async def count_incidents(
        self, *, status: str | None = None, severity: str | None = None,
        service_name: str | None = None,
    ) -> int:
        return await self._incidents.count_incidents(
            self.db, get_tenant_id(), status=status, severity=severity, service_name=service_name,
        )

    async def get_incidents_in_window(self, start: str, end: str) -> list[Incident]:
        return await self._incidents.get_incidents_in_window(self.db, get_tenant_id(), start, end)

    async def get_incidents_for_service(self, service_name: str) -> list[Incident]:
        return await self._incidents.get_incidents_for_service(self.db, get_tenant_id(), service_name)

    # ------------------------------------------------------------------
    # Approvals
    # ------------------------------------------------------------------

    async def save_approval(
        self, approval: ApprovalRequest, *, asked_by: str | None = None, handed: Mapping[str, HandoverRecord] | None = None,
    ) -> None:
        return await self._approvals.save_approval(self.db, get_tenant_id(), approval, asked_by=asked_by, handed=handed)

    async def list_waiting_handovers(self) -> list[WaitingHandover]:
        return await self._approvals.list_waiting_handovers(self.db, get_tenant_id())

    async def take_handover(self, approval_id: str, to: str, expected: HandoverRecord | None) -> bool:
        return await self._approvals.take_handover(self.db, get_tenant_id(), approval_id, to, expected)

    async def missed_handover(self, approval_id: str, to: str, at: datetime) -> None:
        return await self._approvals.missed_handover(self.db, get_tenant_id(), approval_id, to, at)

    async def get_approval(self, approval_id: str) -> ApprovalRequest | None:
        return await self._approvals.get_approval(self.db, get_tenant_id(), approval_id)

    async def get_approval_by_action_id(self, action_id: str) -> ApprovalRequest | None:
        return await self._approvals.get_approval_by_action_id(self.db, get_tenant_id(), action_id)

    async def get_latest_approval_for_service(
        self, agent_id: str, action_type: str, service: str,
    ) -> ApprovalRequest | None:
        return await self._approvals.get_latest_for_service(
            self.db, get_tenant_id(), agent_id, action_type, service,
        )

    async def get_latest_approval_for_freeze(
        self, agent_id: str, action_type: str, freeze_id: str,
    ) -> ApprovalRequest | None:
        return await self._approvals.get_latest_for_freeze(
            self.db, get_tenant_id(), agent_id, action_type, freeze_id,
        )

    async def resolve_pending_approval(
        self, approval_id: str, status: ApprovalStatus, resolved_by: str, resolved_at: datetime,
    ) -> ApprovalRequest | None:
        return await self._approvals.resolve_pending(
            self.db, get_tenant_id(), approval_id, status, resolved_by, resolved_at,
        )

    async def record_approval_execution(
        self, approval_id: str, execution_status: str, execution_result: str, executed_at: datetime,
    ) -> None:
        return await self._approvals.record_execution(
            self.db, get_tenant_id(), approval_id, execution_status, execution_result, executed_at,
        )

    async def mark_approval_outcomes_unknown(
        self, result: str, *, since: datetime, approval_id: str | None = None, resolved_before: datetime | None = None,
    ) -> list[ApprovalRequest]:
        return await self._approvals.mark_outcome_unknown(
            self.db, get_tenant_id(), result, since=since, approval_id=approval_id, resolved_before=resolved_before,
        )

    async def list_approvals(
        self, status: str | None = None, *,
        risk_level: str | None = None, limit: int | None = None,
        offset: int = 0, sort_by: str | None = None, sort_order: str = "desc",
    ) -> list[ApprovalRequest]:
        return await self._approvals.list_approvals(
            self.db, get_tenant_id(), status, risk_level=risk_level, limit=limit,
            offset=offset, sort_by=sort_by, sort_order=sort_order,
        )

    async def count_approvals(
        self, *, status: str | None = None, risk_level: str | None = None,
    ) -> int:
        return await self._approvals.count_approvals(
            self.db, get_tenant_id(), status=status, risk_level=risk_level,
        )

    async def count_approvals_by_action(self, start: datetime, end: datetime) -> list[ApprovalCount]:
        return await self._approvals.count_by_action(self.db, get_tenant_id(), start, end)

    async def count_pending_approvals_by_agent(self) -> dict[str, int]:
        return await self._approvals.count_pending_by_agent(self.db, get_tenant_id())

    # ------------------------------------------------------------------
    # Audit
    # ------------------------------------------------------------------

    async def save_audit_entry(self, entry: AuditEntry) -> None:
        return await self._audit.save_audit_entry(self.db, get_tenant_id(), entry)

    async def list_audit_entries(
        self, agent_id: str | None = None, limit: int = 50, offset: int = 0,
    ) -> list[AuditEntry]:
        return await self._audit.list_audit_entries(
            self.db, get_tenant_id(), agent_id=agent_id, limit=limit, offset=offset,
        )

    async def query_audit_entries(
        self, query: AuditQuery, *, limit: int = 50, offset: int = 0, after: tuple[str, str] | None = None,
    ) -> AuditPage:
        return await self._audit.query_audit_entries(
            self.db, get_tenant_id(), query, limit=limit, offset=offset, after=after,
        )

    async def count_audit_entries(
        self, agent_id: str | None = None, *, query: AuditQuery | None = None,
    ) -> int:
        return await self._audit.count_audit_entries(self.db, get_tenant_id(), agent_id=agent_id, query=query)

    async def audit_activity(self, start: datetime, end: datetime) -> list[AuditActivityCount]:
        return await self._audit.audit_activity(self.db, get_tenant_id(), start, end)

    async def proposal_wait_ends(self, start: datetime, end: datetime) -> list[ProposalWaitEnd]:
        return await self._audit.proposal_wait_ends(self.db, get_tenant_id(), start, end)

    # ------------------------------------------------------------------
    # Notification channels
    # ------------------------------------------------------------------

    async def save_channel(self, channel: NotificationChannel) -> None:
        return await self._notifications.save_channel(self.db, get_tenant_id(), channel)

    async def list_email_channels_all_tenants(self) -> list[tuple[str, NotificationChannel]]:
        return await self._notifications.list_email_channels_all_tenants(self.db)

    async def list_channels(
        self, *, channel_type: str | None = None, enabled: bool | None = None,
        limit: int | None = None, offset: int = 0,
        sort_by: str | None = None, sort_order: str = "desc",
    ) -> list[NotificationChannel]:
        return await self._notifications.list_channels(
            self.db, get_tenant_id(), channel_type=channel_type, enabled=enabled,
            limit=limit, offset=offset, sort_by=sort_by, sort_order=sort_order,
        )

    async def count_channels(
        self, *, channel_type: str | None = None, enabled: bool | None = None,
    ) -> int:
        return await self._notifications.count_channels(
            self.db, get_tenant_id(), channel_type=channel_type, enabled=enabled,
        )

    async def get_channel(self, channel_id: str) -> NotificationChannel | None:
        return await self._notifications.get_channel(self.db, get_tenant_id(), channel_id)

    async def delete_channel(self, channel_id: str) -> bool:
        return await self._notifications.delete_channel(self.db, get_tenant_id(), channel_id)

    async def record_channel_test(self, channel_id: str, status: str, tested_at: str) -> bool:
        return await self._notifications.record_channel_test(
            self.db, get_tenant_id(), channel_id, status, tested_at,
        )

    # ------------------------------------------------------------------
    # Notification history
    # ------------------------------------------------------------------

    async def save_notification(self, record: NotificationRecord) -> None:
        return await self._notifications.save_notification(self.db, get_tenant_id(), record)

    async def list_notifications(
        self, *, limit: int | None = 50, offset: int = 0,
        channel_type: str | None = None, status: str | None = None,
        sort_by: str | None = None, sort_order: str = "desc",
    ) -> list[NotificationRecord]:
        return await self._notifications.list_notifications(
            self.db, get_tenant_id(), limit=limit, offset=offset, channel_type=channel_type,
            status=status, sort_by=sort_by, sort_order=sort_order,
        )

    async def count_notifications(
        self, *, channel_type: str | None = None, status: str | None = None,
    ) -> int:
        return await self._notifications.count_notifications(
            self.db, get_tenant_id(), channel_type=channel_type, status=status,
        )

    async def list_inbox(
        self, user_id: str, *, unread_only: bool = False, limit: int = 50, offset: int = 0,
    ) -> list[tuple[NotificationRecord, bool]]:
        return await self._notifications.list_inbox(
            self.db, get_tenant_id(), user_id, unread_only=unread_only, limit=limit, offset=offset,
        )

    async def count_unread_inbox(self, user_id: str) -> int:
        return await self._notifications.count_unread_inbox(self.db, get_tenant_id(), user_id)

    async def mark_inbox_read(self, user_id: str, notification_id: str) -> bool:
        return await self._notifications.mark_inbox_read(self.db, get_tenant_id(), user_id, notification_id)

    async def mark_all_inbox_read(self, user_id: str) -> int:
        return await self._notifications.mark_all_inbox_read(self.db, get_tenant_id(), user_id)

    # ------------------------------------------------------------------
    # Health scores
    # ------------------------------------------------------------------

    async def save_health_score(
        self, service_name: str, overall_score: float,
        status: str, components: str, computed_at: str,
    ) -> None:
        return await self._health.save_health_score(
            self.db, get_tenant_id(), service_name, overall_score, status, components, computed_at,
        )

    async def get_health_trend(self, service_name: str, since: str) -> list[dict]:
        return await self._health.get_health_trend(self.db, get_tenant_id(), service_name, since)

    # ------------------------------------------------------------------
    # Tenants
    # ------------------------------------------------------------------

    async def save_tenant(
        self,
        tenant_id: str,
        name: str,
        slug: str,
        created_at: str,
    ) -> None:
        """Create a tenant, or rename one (name and slug only: its rate limit stays)."""
        from datetime import datetime, timezone

        now = datetime.now(timezone.utc).isoformat()
        await self.db.execute(
            """INSERT INTO tenants (id, name, slug, is_active, created_at, updated_at)
               VALUES (?, ?, ?, 1, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                 name = EXCLUDED.name,
                 slug = EXCLUDED.slug,
                 updated_at = EXCLUDED.updated_at""",
            (tenant_id, name, slug, created_at, now),
        )
        await self.db.commit()

    async def set_tenant_rate_limit(self, tenant_id: str, rate_limit_rpm: int | None) -> bool:
        """The tenant's own request rate limit (None: the install's). False when there's no such tenant."""
        from datetime import datetime, timezone

        result = await self.db.execute(
            "UPDATE tenants SET rate_limit_rpm = ?, updated_at = ? WHERE id = ?",
            (rate_limit_rpm, datetime.now(timezone.utc).isoformat(), tenant_id),
        )
        await self.db.commit()
        return result.rowcount > 0

    async def get_tenant(self, tenant_id: str) -> dict | None:
        """Get a tenant by ID."""
        result = await self.db.execute(
            "SELECT id, name, slug, rate_limit_rpm, is_active, created_at, updated_at "
            "FROM tenants WHERE id = ?",
            (tenant_id,),
        )
        row = await result.fetchone()
        if row is None:
            return None
        return dict(row)

    async def list_tenants(self) -> list[dict]:
        """List all tenants."""
        result = await self.db.execute(
            "SELECT id, name, slug, rate_limit_rpm, is_active, created_at, updated_at "
            "FROM tenants ORDER BY created_at",
        )
        rows = await result.fetchall()
        return [dict(r) for r in rows]

    async def list_active_tenant_ids(self) -> list[str]:
        """Return tenant_ids for all active tenants."""
        result = await self.db.execute(
            "SELECT id FROM tenants WHERE is_active = 1 ORDER BY created_at",
        )
        rows = await result.fetchall()
        return [r[0] for r in rows]

    # ------------------------------------------------------------------
    # Telemetry events
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Error classifications
    # ------------------------------------------------------------------

    async def save_error_classification(
        self,
        *,
        classification_id: str,
        service_name: str,
        error_category: str,
        root_exception: str | None = None,
        is_retryable: bool = False,
        dependency: str | None = None,
        first_seen: str = "",
        last_seen: str = "",
    ) -> None:
        """Upsert the tenant's error classification record. An id another tenant's record has
        writes nothing and raises AnotherTenantsRowError."""
        from datetime import datetime, timezone

        tenant_id = get_tenant_id()
        if not first_seen:
            first_seen = datetime.now(timezone.utc).isoformat()
        if not last_seen:
            last_seen = first_seen
        async with self.db.execute(
            """INSERT INTO error_classifications
               (id, tenant_id, service_name, error_category, root_exception, is_retryable, dependency, first_seen, last_seen, occurrence_count)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
               ON CONFLICT(id) DO UPDATE SET
                 last_seen = EXCLUDED.last_seen,
                 occurrence_count = error_classifications.occurrence_count + 1
               WHERE error_classifications.tenant_id = EXCLUDED.tenant_id""",
            (classification_id, tenant_id, service_name, error_category, root_exception, int(is_retryable), dependency, first_seen, last_seen),
        ) as cur:
            written = cur.rowcount
        await self.db.commit()
        await refuse_another_tenants_row(self.db, written, "error_classifications", classification_id, tenant_id)

    async def get_error_classifications(self, service_name: str, *, limit: int = 50) -> list[dict]:
        """Get error classifications for a service."""
        tenant_id = get_tenant_id()
        result = await self.db.execute(
            "SELECT id, service_name, error_category, root_exception, is_retryable, dependency, first_seen, last_seen, occurrence_count "
            "FROM error_classifications WHERE tenant_id = ? AND service_name = ? ORDER BY last_seen DESC LIMIT ?",
            (tenant_id, service_name, limit),
        )
        rows = await result.fetchall()
        return [
            {
                "id": r[0], "service_name": r[1], "error_category": r[2],
                "root_exception": r[3], "is_retryable": bool(r[4]),
                "dependency": r[5], "first_seen": r[6], "last_seen": r[7],
                "occurrence_count": r[8],
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Ingest keys
    # ------------------------------------------------------------------

    async def save_ingest_key(
        self,
        key_id: str,
        name: str,
        key_hash: str,
        key_prefix: str,
        client_name: str,
        environment: str,
        rate_limit_rpm: int,
        created_at: str,
        tenant_id: str = "default",
    ) -> None:
        await self.db.execute(
            """INSERT INTO ingest_keys
                 (id, tenant_id, name, key_hash, key_prefix, client_name, environment,
                  rate_limit_rpm, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (key_id, tenant_id, name, key_hash, key_prefix, client_name, environment,
             rate_limit_rpm, created_at),
        )
        await self.db.commit()

    async def add_ingest_key_once(
        self,
        *,
        key_id: str,
        name: str,
        key_hash: str,
        key_prefix: str,
        client_name: str,
        environment: str,
        rate_limit_rpm: int,
        created_at: datetime,
        reveal_ciphertext: str | None,
        reveal_until: datetime | None,
    ) -> bool:
        tenant_id = get_tenant_id()
        now = created_at.isoformat()
        async with self.pool.acquire() as conn, conn.transaction():
            # Two requests at once: the second waits here, then sees the first one's key.
            await conn.execute(
                "SELECT pg_advisory_xact_lock($1, hashtext($2))",
                NAMED_INGEST_KEY_LOCK_KEY, f"{tenant_id}/{name}",
            )
            # revoked_at is UTC isoformat text, so it compares in time order.
            active = await conn.fetchval(
                "SELECT count(*) FROM ingest_keys WHERE tenant_id = $1 AND name = $2"
                " AND (revoked_at IS NULL OR revoked_at > $3)",
                tenant_id, name, now,
            )
            if active:
                return False
            await conn.execute(
                """INSERT INTO ingest_keys
                     (id, tenant_id, name, key_hash, key_prefix, client_name, environment,
                      rate_limit_rpm, created_at, reveal_ciphertext, reveal_until)
                   VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)""",
                key_id, tenant_id, name, key_hash, key_prefix, client_name, environment,
                rate_limit_rpm, now, reveal_ciphertext, reveal_until,
            )
        return True

    async def get_ingest_key_by_hash(self, key_hash: str) -> dict | None:
        result = await self.db.execute(
            """SELECT id, tenant_id, name, key_hash, key_prefix, client_name, environment,
                      rate_limit_rpm, created_at, revoked_at,
                      reveal_ciphertext IS NOT NULL AS reveal_pending
               FROM ingest_keys WHERE key_hash = ?""",
            (key_hash,),
        )
        row = await result.fetchone()
        if row is None:
            return None
        return dict(row)

    async def list_ingest_keys(self) -> list[dict]:
        tenant_id = get_tenant_id()
        result = await self.db.execute(
            """SELECT id, tenant_id, name, key_prefix, client_name, environment,
                      rate_limit_rpm, created_at, revoked_at, last_used_at
               FROM ingest_keys WHERE tenant_id = ? ORDER BY created_at DESC""",
            (tenant_id,),
        )
        rows = await result.fetchall()
        keys = [dict(r) for r in rows]
        for key in keys:
            used = key["last_used_at"]
            key["last_used_at"] = used.isoformat() if used is not None else None
        return keys

    async def get_ingest_key_reveal(self, key_id: str) -> tuple[str, datetime] | None:
        result = await self.db.execute(
            "SELECT reveal_ciphertext, reveal_until FROM ingest_keys"
            " WHERE tenant_id = ? AND id = ? AND reveal_ciphertext IS NOT NULL",
            (get_tenant_id(), key_id),
        )
        row = await result.fetchone()
        if row is None or row["reveal_until"] is None:
            return None
        return row["reveal_ciphertext"], row["reveal_until"]

    async def discard_ingest_key_reveal(self, key_id: str) -> bool:
        result = await self.db.execute(
            "UPDATE ingest_keys SET reveal_ciphertext = NULL, reveal_until = NULL"
            " WHERE tenant_id = ? AND id = ? AND (reveal_ciphertext IS NOT NULL OR reveal_until IS NOT NULL)",
            (get_tenant_id(), key_id),
        )
        await self.db.commit()
        return result.rowcount > 0

    async def discard_expired_ingest_key_reveals(self, now: datetime) -> int:
        result = await self.db.execute(
            "UPDATE ingest_keys SET reveal_ciphertext = NULL, reveal_until = NULL WHERE reveal_until <= ?",
            (now,),
        )
        await self.db.commit()
        return result.rowcount

    async def touch_ingest_key(self, key_id: str, used_at: datetime) -> None:
        await self.db.execute(
            "UPDATE ingest_keys SET last_used_at = ? WHERE tenant_id = ? AND id = ?"
            " AND (last_used_at IS NULL OR last_used_at < ?)",
            (used_at, get_tenant_id(), key_id, used_at),
        )
        await self.db.commit()

    async def revoke_ingest_key(self, key_id: str) -> bool:
        from datetime import datetime, timezone

        tenant_id = get_tenant_id()
        now = datetime.now(timezone.utc).isoformat()
        # A rotated key in its grace period has a future revoked_at: revoking ends it now.
        # Both sides are UTC isoformat strings, so they compare in time order.
        # A revoked key is never shown again, so its kept copy goes too.
        result = await self.db.execute(
            "UPDATE ingest_keys SET revoked_at = ?, reveal_ciphertext = NULL, reveal_until = NULL"
            " WHERE tenant_id = ? AND id = ? AND (revoked_at IS NULL OR revoked_at > ?)",
            (now, tenant_id, key_id, now),
        )
        await self.db.commit()
        return result.rowcount > 0

    async def deprecate_ingest_key(self, key_id: str, grace_hours: int) -> bool:
        from datetime import datetime, timedelta, timezone

        tenant_id = get_tenant_id()
        retires_at = (datetime.now(timezone.utc) + timedelta(hours=grace_hours)).isoformat()
        # Rotated: the new key replaces it, so its kept copy is never shown again.
        result = await self.db.execute(
            "UPDATE ingest_keys SET revoked_at = ?, reveal_ciphertext = NULL, reveal_until = NULL"
            " WHERE tenant_id = ? AND id = ? AND revoked_at IS NULL",
            (retires_at, tenant_id, key_id),
        )
        await self.db.commit()
        return result.rowcount > 0

    # ------------------------------------------------------------------
    # Alert Rules
    # ------------------------------------------------------------------

    async def save_alert_rule(self, rule: dict) -> None:
        return await self._alert_rules.save_alert_rule(self.db, get_tenant_id(), rule)

    async def get_alert_rule(self, rule_id: str) -> dict | None:
        return await self._alert_rules.get_alert_rule(self.db, get_tenant_id(), rule_id)

    async def list_alert_rules(
        self, *, service_name: str | None = None, enabled: bool | None = None,
        limit: int | None = None, offset: int = 0,
    ) -> list[dict]:
        return await self._alert_rules.list_alert_rules(
            self.db, get_tenant_id(),
            service_name=service_name, enabled=enabled, limit=limit, offset=offset,
        )

    async def delete_alert_rule(self, rule_id: str) -> bool:
        return await self._alert_rules.delete_alert_rule(self.db, get_tenant_id(), rule_id)

    async def update_alert_rule(self, rule_id: str, updates: dict) -> bool:
        return await self._alert_rules.update_alert_rule(self.db, get_tenant_id(), rule_id, updates)

    async def get_rules_for_service_op(self, service_name: str, operation_name: str) -> list[dict]:
        return await self._alert_rules.get_rules_for_service_op(
            self.db, get_tenant_id(), service_name, operation_name,
        )

    # ------------------------------------------------------------------
    # Spans (APM Trace Storage)
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # LLM Usage
    # ------------------------------------------------------------------

    async def save_llm_usage(self, record: dict) -> None:
        return await self._llm_usage.save_llm_usage(self.db, get_tenant_id(), record)

    async def list_llm_usage(
        self, *, agent_id: str | None = None, model: str | None = None,
        since: str | None = None, limit: int = 100, offset: int = 0,
    ) -> list[dict]:
        return await self._llm_usage.list_usage(
            self.db, get_tenant_id(),
            agent_id=agent_id, model=model, since=since, limit=limit, offset=offset,
        )

    async def get_llm_usage_summary(
        self, *, agent_id: str | None = None, since: str | None = None,
    ) -> dict:
        return await self._llm_usage.get_usage_summary(
            self.db, get_tenant_id(), agent_id=agent_id, since=since,
        )

    async def get_llm_cost_by_agent(self, *, since: str | None = None) -> list[dict]:
        return await self._llm_usage.get_cost_by_agent(self.db, get_tenant_id(), since=since)

    async def get_llm_cost_by_model(self, *, since: str | None = None) -> list[dict]:
        return await self._llm_usage.get_cost_by_model(self.db, get_tenant_id(), since=since)

    async def get_llm_daily_cost(self, *, since: str | None = None) -> list[dict]:
        return await self._llm_usage.get_daily_cost(self.db, get_tenant_id(), since=since)

    # ------------------------------------------------------------------
    # Ingest Usage
    # ------------------------------------------------------------------

    async def record_ingest_usage(
        self, tenant_id: str, signal_type: str, count: int, *, day: str | None = None,
    ) -> None:
        return await self._ingest_usage.record_usage(self.db, tenant_id, signal_type, count, day=day)

    async def get_ingest_usage_totals(
        self, tenant_id: str, *, start_day: str | None = None, end_day: str | None = None,
    ) -> dict:
        return await self._ingest_usage.get_tenant_totals(
            self.db, tenant_id, start_day=start_day, end_day=end_day,
        )

    async def get_ingest_usage_monthly(self, tenant_id: str, month: str) -> dict:
        return await self._ingest_usage.get_tenant_monthly(self.db, tenant_id, month)

    async def get_ingest_usage_daily(
        self, tenant_id: str, *, start_day: str | None = None, end_day: str | None = None,
    ) -> list[dict]:
        return await self._ingest_usage.get_tenant_daily(
            self.db, tenant_id, start_day=start_day, end_day=end_day,
        )

    # ------------------------------------------------------------------
    # Agent settings
    # ------------------------------------------------------------------

    async def list_agent_settings(self, tenant_id: str) -> dict[str, AgentConfig]:
        return await self._agent_settings.list_settings(self.db, tenant_id)

    async def list_all_agent_settings(self) -> dict[tuple[str, str], AgentConfig]:
        return await self._agent_settings.list_all_settings(self.db)

    async def save_agent_settings(
        self, tenant_id: str, agent_id: str, config: AgentConfig, updated_by: str | None,
    ) -> None:
        return await self._agent_settings.save_settings(self.db, tenant_id, agent_id, config, updated_by)

    # ------------------------------------------------------------------
    # Alert history
    # ------------------------------------------------------------------

    async def record_alert_change(self, entry: AlertHistoryEntry) -> bool:
        # No service layer above: the callers are agents, so the running cycle is stamped here, as the audit log does.
        return await self._alert_history.record(self.db, get_tenant_id(), entry, current_cycle_id())

    async def list_alert_history(
        self,
        *,
        source: str | None = None,
        alert_key: str | None = None,
        service: str | None = None,
        since: datetime | None = None,
        limit: int = 200,
    ) -> list[AlertHistoryEntry]:
        return await self._alert_history.list(
            self.db, get_tenant_id(), source=source, alert_key=alert_key, service=service, since=since, limit=limit,
        )

    # ------------------------------------------------------------------
    # Agent memory
    # ------------------------------------------------------------------

    async def load_agent_memory(
        self, agent_id: str, tenant_id: str | None = None,
    ) -> dict[str, dict[str, object]]:
        return await self._agent_memory.load(self.db, agent_id, tenant_id)

    async def load_agent_memory_prefix(self, agent_id: str, tenant_id: str, prefix: str) -> dict[str, object]:
        return await self._agent_memory.load_prefix(self.db, agent_id, tenant_id, prefix)

    async def save_agent_memory(self, tenant_id: str, agent_id: str, items: dict[str, object]) -> None:
        return await self._agent_memory.save(self.db, tenant_id, agent_id, items)

    async def import_agent_memory(self, tenant_id: str, agent_id: str, items: dict[str, object]) -> int:
        return await self._agent_memory.insert_missing(self.db, tenant_id, agent_id, items)

    @asynccontextmanager
    async def agent_memory_import_lock(self) -> AsyncIterator[None]:
        async with self._pool.acquire() as conn, advisory_lock(conn, AGENT_MEMORY_IMPORT_LOCK_KEY):
            yield

    # ------------------------------------------------------------------
    # Deploy freezes (current tenant)
    # ------------------------------------------------------------------

    async def start_deploy_freeze(
        self, service: str, reason: str, started_by: str, *, sli_sets: dict[str, str] | None = None,
    ) -> tuple[DeployFreeze, bool]:
        return await self._deploy_freezes.start(self.db, get_tenant_id(), service, reason, started_by, sli_sets=sli_sets)

    async def lift_deploy_freeze(
        self, service: str, lifted_by: str, *, freeze_id: str | None = None,
    ) -> DeployFreeze | None:
        return await self._deploy_freezes.lift(self.db, get_tenant_id(), service, lifted_by, freeze_id=freeze_id)

    async def get_active_deploy_freeze(self, service: str) -> DeployFreeze | None:
        return await self._deploy_freezes.get_active(self.db, get_tenant_id(), service)

    async def list_active_deploy_freezes(self) -> list[DeployFreeze]:
        return await self._deploy_freezes.list_active(self.db, get_tenant_id())

    async def list_deploy_freezes_since(self, since: datetime) -> list[DeployFreeze]:
        return await self._deploy_freezes.list_since(self.db, get_tenant_id(), since)

    # ------------------------------------------------------------------
    # Deploys (current tenant)
    # ------------------------------------------------------------------

    async def record_deployment(self, deployment: Deployment) -> Deployment:
        return await self._deployments.record(self.db, get_tenant_id(), deployment)

    async def attach_noticed_deployment(self, deployment: Deployment, *, within: timedelta) -> Deployment | None:
        return await self._deployments.attach_noticed(self.db, get_tenant_id(), deployment, within=within)

    async def record_new_version_deployment(self, deployment: Deployment) -> Deployment | None:
        return await self._deployments.record_new_version(self.db, get_tenant_id(), deployment)

    async def deployment_versions(self, service: str) -> tuple[Deployment | None, set[str]]:
        return await self._deployments.versions(self.db, get_tenant_id(), service)

    async def list_deployments(
        self, *, start: datetime, end: datetime, service: str | None = None, limit: int = 100,
    ) -> list[Deployment]:
        return await self._deployments.list(
            self.db, get_tenant_id(), start=start, end=end, service=service, limit=limit,
        )

    # ------------------------------------------------------------------
    # SLO correction windows (current tenant)
    # ------------------------------------------------------------------

    async def create_correction_window(self, window: CorrectionWindow) -> None:
        return await self._correction_windows.create(self.db, get_tenant_id(), window)

    async def create_correction_window_if_free(self, window: CorrectionWindow) -> bool:
        async with self.db.transaction() as tx:
            return await self._correction_windows.create_if_free(tx, get_tenant_id(), window)

    async def delete_correction_window(self, slo_id: str, window_id: str, audit: AuditEntry) -> CorrectionWindow | None:
        tenant_id = get_tenant_id()
        async with self.db.transaction() as tx:
            window = await self._correction_windows.delete(tx, tenant_id, slo_id, window_id)
            if window is None:
                return None
            await self._audit.save_audit_entry(tx, tenant_id, audit)
        return window

    async def list_correction_windows(
        self, slo_id: str, ending_after: datetime | None = None,
    ) -> list[CorrectionWindow]:
        return await self._correction_windows.list(self.db, get_tenant_id(), slo_id, ending_after)

    async def list_correction_windows_ending_after(self, ending_after: datetime) -> list[CorrectionWindow]:
        return await self._correction_windows.list_ending_after(self.db, get_tenant_id(), ending_after)

    async def list_correction_windows_overlapping(
        self, slo_id: str, start: datetime, end: datetime,
    ) -> list[CorrectionWindow]:
        return await self._correction_windows.list_overlapping(self.db, get_tenant_id(), slo_id, start, end)

    async def correction_window_overlaps(self, slo_id: str, start: datetime, end: datetime) -> bool:
        return await self._correction_windows.overlaps(self.db, get_tenant_id(), slo_id, start, end)
