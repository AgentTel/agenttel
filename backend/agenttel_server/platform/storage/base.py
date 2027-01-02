"""Abstract interface for platform storage backends.

Defines the full public API that any storage implementation must provide.
"""

from __future__ import annotations

import abc
from collections.abc import Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import datetime, timedelta
from enum import Enum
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
    CorrectionWindow,
    RemovedSlo,
    SloBudget,
    SloDefinition,
    SloProposal,
    SloRemoval,
)
from agenttel_server.models.telemetry_store import ServiceEdge


class Unchanged(Enum):
    """The type of ``UNCHANGED``: a value ``update_incident_state`` leaves as it is."""

    UNCHANGED = "unchanged"


# Default for update_incident_state's resolved_at, where None means "clear it".
UNCHANGED = Unchanged.UNCHANGED


class StorageBackend(abc.ABC):
    """Abstract storage interface.

    All methods are async.  Concrete implementations must override
    every abstract method below.
    """

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    @abc.abstractmethod
    async def initialize(self, *, schema: bool = True) -> None:
        """Connect; with ``schema``, also apply the DDL."""

    @abc.abstractmethod
    async def close(self) -> None: ...

    async def apply_schema(self, ddl: str) -> None:
        """Apply additional idempotent DDL (plugin tables) after the core schema."""
        raise NotImplementedError

    @abc.abstractmethod
    async def commit(self) -> None: ...

    @abc.abstractmethod
    async def ensure_default_tenant(self) -> None:
        """Ensure the 'default' tenant exists. Idempotent — safe to call on every startup."""
        ...

    # ------------------------------------------------------------------
    # Tenants
    # ------------------------------------------------------------------

    @abc.abstractmethod
    async def save_tenant(self, tenant_id: str, name: str, slug: str, created_at: str) -> None:
        """Create a tenant, or rename one (name and slug only: its rate limit stays)."""

    @abc.abstractmethod
    async def set_tenant_rate_limit(self, tenant_id: str, rate_limit_rpm: int | None) -> bool:
        """The tenant's own request rate limit (None: the install's). False when there's no such tenant."""

    @abc.abstractmethod
    async def get_tenant(self, tenant_id: str) -> dict | None: ...

    @abc.abstractmethod
    async def list_tenants(self) -> list[dict]: ...

    @abc.abstractmethod
    async def list_active_tenant_ids(self) -> list[str]: ...

    # ------------------------------------------------------------------
    # Services
    # ------------------------------------------------------------------

    @abc.abstractmethod
    async def save_service(self, service: Service) -> None: ...

    @abc.abstractmethod
    async def get_service(self, name: str) -> Service | None: ...

    @abc.abstractmethod
    async def save_measured_dependencies(
        self, edges: Sequence[ServiceEdge], *, measured_at: datetime, window_seconds: float,
    ) -> None:
        """Upsert dependencies with the calls the derive pass measured from traces.

        Writes only the measured columns: the SDK's declared values stay as they are.
        """

    @abc.abstractmethod
    async def record_service_statuses(self, statuses: Mapping[str, str], at: datetime) -> list[str]:
        """Record each named service's status; ``status_since`` becomes ``at`` only for a service
        whose status changed (one atomic statement). Returns the services that changed.
        The worker calls this after the SLO agent saves budgets; an API read never does.
        """

    async def get_service_owner(self, service_name: str) -> dict | None:
        """Get service owner info from service metadata."""
        try:
            svc = await self.get_service(service_name)
            if svc and hasattr(svc, 'metadata') and isinstance(svc.metadata, dict):
                owner = svc.metadata.get('owner')
                if owner and isinstance(owner, dict):
                    return {"name": owner.get("name", ""), "team": owner.get("team", ""), "contact": owner.get("contact", "")}
            return None
        except Exception:
            return None

    @abc.abstractmethod
    async def list_services(
        self,
        *,
        tier: str | None = None,
        search: str | None = None,
        limit: int | None = None,
        offset: int = 0,
        sort_by: str | None = None,
        sort_order: str = "desc",
    ) -> list[Service]: ...

    @abc.abstractmethod
    async def count_services(
        self,
        *,
        tier: str | None = None,
        search: str | None = None,
    ) -> int: ...

    @abc.abstractmethod
    async def service_sightings(self) -> ServiceSightings:
        """The tenant's first service sighting (when, which service) and its latest."""

    # ------------------------------------------------------------------
    # Operations
    # ------------------------------------------------------------------

    @abc.abstractmethod
    async def save_operation(self, operation: Operation) -> None: ...

    @abc.abstractmethod
    async def get_operations(self, service_name: str) -> list[Operation]: ...

    @abc.abstractmethod
    async def list_operations(self) -> list[Operation]:
        """Every operation of the tenant in one query (the operations table's own columns:
        no metric overlay, unlike ``get_operations``)."""

    # ------------------------------------------------------------------
    # Metrics (current snapshots)
    # ------------------------------------------------------------------

    @abc.abstractmethod
    async def record_metrics(
        self, service_name: str, operation_name: str, metrics: dict[str, float],
    ) -> None: ...

    @abc.abstractmethod
    async def get_metrics(
        self, service_name: str, operation_name: str,
    ) -> dict[str, float] | None: ...

    @abc.abstractmethod
    async def get_metrics_batch(
        self, pairs: list[tuple[str, str]],
    ) -> dict[tuple[str, str], dict[str, float]]: ...

    @abc.abstractmethod
    async def record_metrics_batch(
        self, rows: list[tuple[str, str, str, float, str]],
    ) -> int: ...

    # ------------------------------------------------------------------
    # Metrics Timeseries
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # SLOs
    # ------------------------------------------------------------------

    @abc.abstractmethod
    async def save_slo(self, slo: SloDefinition) -> None: ...

    @abc.abstractmethod
    async def get_slo(self, slo_id: str) -> SloDefinition | None: ...

    @abc.abstractmethod
    async def get_removed_slo(self, slo_id: str) -> RemovedSlo | None:
        """The SLO if it was removed: for saying so. get_slo and every other read of SLOs
        leave a removed one out."""

    @abc.abstractmethod
    async def list_removed_slos(self) -> list[RemovedSlo]:
        """The tenant's removed SLOs, newest removal first."""

    @abc.abstractmethod
    async def remove_slo(self, slo_id: str, removed_by: str, audit: AuditEntry) -> SloRemoval | None:
        """Remove an SLO all at once, in one transaction: mark it removed (its row and history
        stay), expire what's waiting on it (proposals for the same service, operation and type,
        approvals: see ApprovalRepository.expire_for_removed_slo) and save ``audit`` with what
        was closed in its output. None, changing nothing, if there's no such SLO in the tenant
        or it's already removed."""

    @abc.abstractmethod
    async def update_slo(
        self, slo_id: str, fields: dict[str, Any]
    ) -> SloDefinition | None: ...

    @abc.abstractmethod
    async def list_slos(
        self,
        service_name: str | None = None,
        *,
        slo_type: str | None = None,
        limit: int | None = None,
        offset: int = 0,
        sort_by: str | None = None,
        sort_order: str = "desc",
        removed_after: datetime | None = None,
    ) -> list[SloDefinition]: ...

    @abc.abstractmethod
    async def count_slos(
        self,
        *,
        service_name: str | None = None,
        slo_type: str | None = None,
        search: str | None = None,
    ) -> int: ...

    @abc.abstractmethod
    async def list_slos_with_budgets(
        self,
        *,
        service_name: str | None = None,
        slo_type: str | None = None,
        search: str | None = None,
        limit: int | None = None,
        offset: int = 0,
        sort_by: str | None = None,
        sort_order: str = "desc",
    ) -> list[dict]: ...

    @abc.abstractmethod
    async def count_slos_by_burn_status(
        self,
        *,
        service_name: str | None = None,
        slo_type: str | None = None,
        search: str | None = None,
    ) -> dict[str, int]: ...

    # ------------------------------------------------------------------
    # SLO Budgets
    # ------------------------------------------------------------------

    @abc.abstractmethod
    async def save_slo_budget(self, budget: SloBudget) -> None: ...

    @abc.abstractmethod
    async def mark_slo_budgets_stale(self, slo_ids: Sequence[str], at: datetime) -> None:
        """These SLOs couldn't be measured: their last budgets say so, from ``at``, until the
        next save. A status of healthy or warming_up reads stale meanwhile."""

    @abc.abstractmethod
    async def get_slo_budget(self, slo_id: str) -> SloBudget | None: ...

    @abc.abstractmethod
    async def get_all_slo_budgets(self) -> dict[str, SloBudget]: ...

    # ------------------------------------------------------------------
    # SLO Proposals
    # ------------------------------------------------------------------

    @abc.abstractmethod
    async def save_slo_proposal(self, proposal: SloProposal) -> None: ...

    @abc.abstractmethod
    async def accept_slo_proposal(
        self,
        proposal: SloProposal,
        slo: SloDefinition | None = None,
        audit: AuditEntry | None = None,
    ) -> bool:
        """Accept a pending proposal all at once, in one transaction: save it as
        approved (its status, decided_by, decided_at, slo_id and target, from
        ``proposal``) only if it is still pending, with the SLO it creates and the
        accept's audit entry. False, saving nothing, when it is no longer pending
        (another request decided it first)."""

    @abc.abstractmethod
    async def list_slo_proposals(
        self,
        status: str | None = None,
        *,
        limit: int | None = None,
        offset: int = 0,
        sort_by: str | None = None,
        sort_order: str = "desc",
    ) -> list[SloProposal]: ...

    @abc.abstractmethod
    async def count_slo_proposals(self, *, status: str | None = None) -> int: ...

    @abc.abstractmethod
    async def get_slo_proposal(self, proposal_id: str) -> SloProposal | None: ...

    # ------------------------------------------------------------------
    # SLO Coverage Map
    # ------------------------------------------------------------------

    @abc.abstractmethod
    async def expire_freeze_requests(self, services: Sequence[str], reason: str, at: datetime) -> list[ApprovalRequest]:
        """Close pending freeze requests for these services that rest on a budget
        (ApprovalRepository.expire_freeze_requests)."""
        ...

    @abc.abstractmethod
    async def expire_external_calls(
        self, reason: str, at: datetime, *, server: str | None = None, asked_before: datetime | None = None,
    ) -> list[ApprovalRequest]:
        """Close pending calls to an external MCP server's tool: those to ``server``, or asked before
        ``asked_before``, their held arguments removed in the same statement (ApprovalRepository.expire_external_calls)."""
        ...

    @abc.abstractmethod
    async def expire_lift_requests(self, approval_ids: Sequence[str], reason: str, at: datetime) -> list[ApprovalRequest]:
        """Close these requests to lift a freeze, those still pending that name the freeze they're about:
        the Error Budget agent's own, and a person's override or lift through a tool that kept it
        (ApprovalRepository.expire_lift_requests)."""
        ...

    async def get_slo_coverage_map(self) -> list[dict]: ...

    # ------------------------------------------------------------------
    # Incidents
    # ------------------------------------------------------------------

    @abc.abstractmethod
    async def save_incident(self, incident: Incident) -> None: ...

    @abc.abstractmethod
    async def append_incident_event(self, incident_id: str, event: IncidentEvent) -> bool:
        """Add one row to the incident's timeline, leaving its other rows as they are;
        False when the tenant has no incident with this id
        (IncidentRepository.append_incident_event)."""
        ...

    @abc.abstractmethod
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
        """Change the incident's state only if its status is still ``expected_status``
        (and, with ``raise_severity_only``, only if that raises its severity);
        False when it moved, the severity wouldn't rise, or the tenant has no such
        incident (IncidentRepository.update_incident_state)."""
        ...

    @abc.abstractmethod
    async def get_incident(self, incident_id: str) -> Incident | None: ...

    @abc.abstractmethod
    async def list_incidents(
        self,
        status: str | None = None,
        *,
        severity: str | None = None,
        service_name: str | None = None,
        limit: int | None = None,
        offset: int = 0,
        sort_by: str | None = None,
        sort_order: str = "desc",
    ) -> list[Incident]: ...

    @abc.abstractmethod
    async def count_incidents(
        self,
        *,
        status: str | None = None,
        severity: str | None = None,
        service_name: str | None = None,
    ) -> int: ...

    @abc.abstractmethod
    async def get_incidents_in_window(
        self, start: str, end: str,
    ) -> list[Incident]: ...

    @abc.abstractmethod
    async def get_incidents_for_service(
        self, service_name: str,
    ) -> list[Incident]: ...

    # ------------------------------------------------------------------
    # Approvals
    # ------------------------------------------------------------------

    @abc.abstractmethod
    async def save_approval(
        self, approval: ApprovalRequest, *, asked_by: str | None = None, handed: Mapping[str, HandoverRecord] | None = None,
    ) -> None:
        """Save a request. ``asked_by``: the person who made it, if one did. ``handed``: who has it so far, {} for
        nobody yet; None keeps it out of the channels. Saving it again changes neither."""
        ...

    @abc.abstractmethod
    async def list_waiting_handovers(self) -> list[WaitingHandover]:
        """The requests still waiting on a person that go to channels, oldest first, and who has each."""
        ...

    @abc.abstractmethod
    async def take_handover(self, approval_id: str, to: str, expected: HandoverRecord | None) -> bool:
        """Put ``to`` (a channel's id, or the bell) down as having the request, if it still waits on a person and
        ``to``'s record is still ``expected`` (None: it has none). Whether it did: of two senders, one is told True
        (ApprovalRepository.take_handover)."""
        ...

    @abc.abstractmethod
    async def missed_handover(self, approval_id: str, to: str, at: datetime) -> None:
        """The request didn't reach ``to``, which was down as having it: it's owed it again."""
        ...

    @abc.abstractmethod
    async def get_approval(self, approval_id: str) -> ApprovalRequest | None: ...

    @abc.abstractmethod
    async def get_approval_by_action_id(self, action_id: str) -> ApprovalRequest | None: ...

    @abc.abstractmethod
    async def get_latest_approval_for_service(
        self, agent_id: str, action_type: str, service: str,
    ) -> ApprovalRequest | None:
        """The newest request by an agent for an action type on a service."""

    @abc.abstractmethod
    async def get_latest_approval_for_freeze(
        self, agent_id: str, action_type: str, freeze_id: str,
    ) -> ApprovalRequest | None:
        """The newest request by an agent for an action type about one freeze (its params' freeze_id)."""

    @abc.abstractmethod
    async def resolve_pending_approval(
        self, approval_id: str, status: ApprovalStatus, resolved_by: str, resolved_at: datetime,
    ) -> ApprovalRequest | None:
        """Approve or reject a request only if it is still pending; None otherwise."""

    @abc.abstractmethod
    async def record_approval_execution(
        self, approval_id: str, execution_status: str, execution_result: str, executed_at: datetime,
    ) -> None: ...

    @abc.abstractmethod
    async def mark_approval_outcomes_unknown(
        self, result: str, *, since: datetime, approval_id: str | None = None, resolved_before: datetime | None = None,
    ) -> list[ApprovalRequest]:
        """Mark approved requests with no outcome saved, ``approval_id`` or those approved before ``resolved_before``,
        and at or after ``since``, as unknown (ApprovalRepository.mark_outcome_unknown)."""
        ...

    @abc.abstractmethod
    async def list_approvals(
        self,
        status: str | None = None,
        *,
        risk_level: str | None = None,
        limit: int | None = None,
        offset: int = 0,
        sort_by: str | None = None,
        sort_order: str = "desc",
    ) -> list[ApprovalRequest]: ...

    @abc.abstractmethod
    async def count_approvals(
        self,
        *,
        status: str | None = None,
        risk_level: str | None = None,
    ) -> int: ...

    @abc.abstractmethod
    async def count_approvals_by_action(self, start: datetime, end: datetime) -> list[ApprovalCount]:
        """Requests created in [start, end), counted by agent, action type and status now."""

    @abc.abstractmethod
    async def count_pending_approvals_by_agent(self) -> dict[str, int]:
        """Requests waiting for a person, by the agent that asked: {agent id: count}, agents with none left out."""

    # ------------------------------------------------------------------
    # Audit
    # ------------------------------------------------------------------

    @abc.abstractmethod
    async def save_audit_entry(self, entry: AuditEntry) -> None: ...

    @abc.abstractmethod
    async def list_audit_entries(
        self,
        agent_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[AuditEntry]: ...

    @abc.abstractmethod
    async def query_audit_entries(
        self,
        query: AuditQuery,
        *,
        limit: int = 50,
        offset: int = 0,
        after: tuple[str, str] | None = None,
    ) -> AuditPage:
        """Entries matching ``query`` in ``query.order`` (newest first by default); ``after`` is the
        previous page's ``next_key``, from the same order."""

    @abc.abstractmethod
    async def count_audit_entries(
        self, agent_id: str | None = None, *, query: AuditQuery | None = None,
    ) -> int: ...

    @abc.abstractmethod
    async def audit_activity(self, start: datetime, end: datetime) -> list[AuditActivityCount]:
        """Rows in [start, end) that stand for an action carried out, refused or only recorded,
        grouped by actor, action type, outcome, service, operation and the latency decision they are,
        each group with its newest row's time (audit_facts.counts_as_action)."""

    @abc.abstractmethod
    async def proposal_wait_ends(self, start: datetime, end: datetime) -> list[ProposalWaitEnd]:
        """By service, operation and SLO type (latency, availability): the newest request to propose an SLO of
        the type, request to create one still waiting for a person at ``end``, or SLO of the type made, in
        [start, end), and whether it has an SLO of the type at ``end`` (audit_summary's still-waiting rule)."""

    # ------------------------------------------------------------------
    # Notification channels
    # ------------------------------------------------------------------

    @abc.abstractmethod
    async def save_channel(self, channel: NotificationChannel) -> None: ...

    @abc.abstractmethod
    async def list_channels(
        self,
        *,
        channel_type: str | None = None,
        enabled: bool | None = None,
        limit: int | None = None,
        offset: int = 0,
        sort_by: str | None = None,
        sort_order: str = "desc",
    ) -> list[NotificationChannel]: ...

    @abc.abstractmethod
    async def list_email_channels_all_tenants(self) -> list[tuple[str, NotificationChannel]]: ...

    @abc.abstractmethod
    async def count_channels(
        self,
        *,
        channel_type: str | None = None,
        enabled: bool | None = None,
    ) -> int: ...

    @abc.abstractmethod
    async def get_channel(self, channel_id: str) -> NotificationChannel | None: ...

    @abc.abstractmethod
    async def delete_channel(self, channel_id: str) -> bool: ...

    @abc.abstractmethod
    async def record_channel_test(self, channel_id: str, status: str, tested_at: str) -> bool:
        """Keep how the tenant's channel's last Test went (``delivered`` or ``failed``) and when; False when there is no such channel."""

    # ------------------------------------------------------------------
    # Notification history
    # ------------------------------------------------------------------

    @abc.abstractmethod
    async def save_notification(self, record: NotificationRecord) -> None: ...

    @abc.abstractmethod
    async def list_notifications(
        self,
        *,
        limit: int | None = 50,
        offset: int = 0,
        channel_type: str | None = None,
        status: str | None = None,
        sort_by: str | None = None,
        sort_order: str = "desc",
    ) -> list[NotificationRecord]: ...

    @abc.abstractmethod
    async def count_notifications(
        self,
        *,
        channel_type: str | None = None,
        status: str | None = None,
    ) -> int: ...

    @abc.abstractmethod
    async def list_inbox(
        self, user_id: str, *, unread_only: bool = False, limit: int = 50, offset: int = 0,
    ) -> list[tuple[NotificationRecord, bool]]:
        """In-app notifications, newest first, each with whether this user has read it."""

    @abc.abstractmethod
    async def count_unread_inbox(self, user_id: str) -> int: ...

    @abc.abstractmethod
    async def mark_inbox_read(self, user_id: str, notification_id: str) -> bool:
        """False when the tenant has no such in-app notification."""

    @abc.abstractmethod
    async def mark_all_inbox_read(self, user_id: str) -> int:
        """How many notifications this marked read."""

    # ------------------------------------------------------------------
    # Health scores
    # ------------------------------------------------------------------

    @abc.abstractmethod
    async def save_health_score(
        self,
        service_name: str,
        overall_score: float,
        status: str,
        components: str,
        computed_at: str,
    ) -> None: ...

    @abc.abstractmethod
    async def get_health_trend(
        self, service_name: str, since: str,
    ) -> list[dict]: ...

    # ------------------------------------------------------------------
    # Error classifications
    # ------------------------------------------------------------------

    @abc.abstractmethod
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
    ) -> None: ...

    @abc.abstractmethod
    async def get_error_classifications(self, service_name: str, *, limit: int = 50) -> list[dict]: ...

    # ------------------------------------------------------------------
    # Ingestion keys
    # ------------------------------------------------------------------

    @abc.abstractmethod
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
    ) -> None: ...

    @abc.abstractmethod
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
        """Add the key unless this tenant has an active key named ``name``; True when added.

        ``reveal_ciphertext`` (the raw key, encrypted) may be shown again until ``reveal_until``.
        """

    @abc.abstractmethod
    async def get_ingest_key_by_hash(self, key_hash: str) -> dict | None:
        """The key's row, any tenant; ``reveal_pending`` says whether a kept copy waits for its first span."""

    @abc.abstractmethod
    async def list_ingest_keys(self) -> list[dict]:
        """This tenant's keys, newest first, without hashes or kept copies."""

    @abc.abstractmethod
    async def get_ingest_key_reveal(self, key_id: str) -> tuple[str, datetime] | None:
        """The key's kept copy (ciphertext) and until when it may be shown, or None."""

    @abc.abstractmethod
    async def discard_ingest_key_reveal(self, key_id: str) -> bool:
        """Set the key's kept copy to NULL for good; True when there was one."""

    @abc.abstractmethod
    async def discard_expired_ingest_key_reveals(self, now: datetime) -> int:
        """Set every tenant's kept copies whose time is up to NULL; returns how many."""

    @abc.abstractmethod
    async def touch_ingest_key(self, key_id: str, used_at: datetime) -> None:
        """Record that ingest accepted the key at ``used_at`` (never moves it back)."""

    @abc.abstractmethod
    async def revoke_ingest_key(self, key_id: str) -> bool: ...

    @abc.abstractmethod
    async def deprecate_ingest_key(self, key_id: str, grace_hours: int) -> bool:
        """Keep the key working for ``grace_hours``, then treat it as revoked."""

    # ------------------------------------------------------------------
    # Alert Rules
    # ------------------------------------------------------------------

    @abc.abstractmethod
    async def save_alert_rule(self, rule: dict) -> None: ...

    @abc.abstractmethod
    async def get_alert_rule(self, rule_id: str) -> dict | None: ...

    @abc.abstractmethod
    async def list_alert_rules(
        self,
        *,
        service_name: str | None = None,
        enabled: bool | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[dict]: ...

    @abc.abstractmethod
    async def delete_alert_rule(self, rule_id: str) -> bool: ...

    @abc.abstractmethod
    async def update_alert_rule(self, rule_id: str, updates: dict) -> bool: ...

    @abc.abstractmethod
    async def get_rules_for_service_op(self, service_name: str, operation_name: str) -> list[dict]: ...

    # ------------------------------------------------------------------
    # Spans (APM Trace Storage)
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # LLM Usage
    # ------------------------------------------------------------------

    @abc.abstractmethod
    async def save_llm_usage(self, record: dict) -> None: ...

    @abc.abstractmethod
    async def list_llm_usage(
        self,
        *,
        agent_id: str | None = None,
        model: str | None = None,
        since: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict]: ...

    @abc.abstractmethod
    async def get_llm_usage_summary(
        self,
        *,
        agent_id: str | None = None,
        since: str | None = None,
    ) -> dict: ...

    @abc.abstractmethod
    async def get_llm_cost_by_agent(self, *, since: str | None = None) -> list[dict]: ...

    @abc.abstractmethod
    async def get_llm_cost_by_model(self, *, since: str | None = None) -> list[dict]: ...

    @abc.abstractmethod
    async def get_llm_daily_cost(self, *, since: str | None = None) -> list[dict]: ...

    # ------------------------------------------------------------------
    # Ingest Usage (durable per-tenant ingestion counters)
    # ------------------------------------------------------------------

    @abc.abstractmethod
    async def record_ingest_usage(
        self, tenant_id: str, signal_type: str, count: int, *, day: str | None = None,
    ) -> None: ...

    @abc.abstractmethod
    async def get_ingest_usage_totals(
        self, tenant_id: str, *, start_day: str | None = None, end_day: str | None = None,
    ) -> dict: ...

    @abc.abstractmethod
    async def get_ingest_usage_monthly(
        self, tenant_id: str, month: str,
    ) -> dict: ...

    @abc.abstractmethod
    async def get_ingest_usage_daily(
        self, tenant_id: str, *, start_day: str | None = None, end_day: str | None = None,
    ) -> list[dict]: ...

    # ------------------------------------------------------------------
    # Agent settings (each tenant's desired state per agent)
    # ------------------------------------------------------------------

    @abc.abstractmethod
    async def list_agent_settings(self, tenant_id: str) -> dict[str, AgentConfig]: ...

    @abc.abstractmethod
    async def list_all_agent_settings(self) -> dict[tuple[str, str], AgentConfig]: ...

    @abc.abstractmethod
    async def save_agent_settings(
        self, tenant_id: str, agent_id: str, config: AgentConfig, updated_by: str | None,
    ) -> None: ...

    # ------------------------------------------------------------------
    # Agent memory (agents/memory.py)
    # ------------------------------------------------------------------

    @abc.abstractmethod
    async def load_agent_memory(
        self, agent_id: str, tenant_id: str | None = None,
    ) -> dict[str, dict[str, object]]:
        """An agent's keys by tenant: every tenant, or just ``tenant_id``."""

    @abc.abstractmethod
    async def load_agent_memory_prefix(self, agent_id: str, tenant_id: str, prefix: str) -> dict[str, object]:
        """One tenant's keys of an agent that start with ``prefix``, by key."""

    @abc.abstractmethod
    async def save_agent_memory(self, tenant_id: str, agent_id: str, items: dict[str, object]) -> None: ...

    @abc.abstractmethod
    async def import_agent_memory(self, tenant_id: str, agent_id: str, items: dict[str, object]) -> int:
        """Insert keys not stored yet, never overwriting; returns how many."""

    @abc.abstractmethod
    def agent_memory_import_lock(self) -> AbstractAsyncContextManager[None]:
        """Held while importing the old memory files, so workers import once."""

    # ------------------------------------------------------------------
    # Alert history (current tenant; repositories/alert_history.py)
    # ------------------------------------------------------------------

    @abc.abstractmethod
    async def record_alert_change(self, entry: AlertHistoryEntry) -> bool:
        """One change of an alert, or a notice of it on one channel, written once per tenant, source, alert,
        change and channel: True when this call wrote it, False when it was there already (nothing changes). The
        row carries the running agent cycle's id; the entry's own ``id``, ``cycle_id`` and ``recorded_at`` are
        ignored."""

    @abc.abstractmethod
    async def list_alert_history(
        self,
        *,
        source: str | None = None,
        alert_key: str | None = None,
        service: str | None = None,
        since: datetime | None = None,
        limit: int = 200,
    ) -> list[AlertHistoryEntry]:
        """The tenant's alert history, newest change first; ``since`` on when each change happened."""

    # ------------------------------------------------------------------
    # Deploy freezes and SLO correction windows (current tenant)
    # ------------------------------------------------------------------

    @abc.abstractmethod
    async def start_deploy_freeze(
        self, service: str, reason: str, started_by: str, *, sli_sets: dict[str, str] | None = None,
    ) -> tuple[DeployFreeze, bool]:
        """Freeze a service; returns (the active freeze, whether this call started it). ``sli_sets``: which
        set each of its SLOs counted when the Error Budget agent measured it red, None without one."""

    @abc.abstractmethod
    async def lift_deploy_freeze(
        self, service: str, lifted_by: str, *, freeze_id: str | None = None,
    ) -> DeployFreeze | None:
        """Lift the active freeze on ``service``; None when there's none. ``freeze_id``: only while it's that one, in
        the same statement, so a freeze that began since is never lifted: None when it ended or was replaced."""

    @abc.abstractmethod
    async def get_active_deploy_freeze(self, service: str) -> DeployFreeze | None: ...

    @abc.abstractmethod
    async def list_active_deploy_freezes(self) -> list[DeployFreeze]: ...

    @abc.abstractmethod
    async def list_deploy_freezes_since(self, since: datetime) -> list[DeployFreeze]:
        """Freezes active at any time since ``since``, oldest first (the freeze timeline)."""

    # ------------------------------------------------------------------
    # Deploys (current tenant)
    # ------------------------------------------------------------------

    @abc.abstractmethod
    async def record_deployment(self, deployment: Deployment) -> Deployment:
        """Insert a deploy; without a previous_version, the service's last recorded
        version at its deployed_at fills it. Returns the stored row."""

    @abc.abstractmethod
    async def attach_noticed_deployment(self, deployment: Deployment, *, within: timedelta) -> Deployment | None:
        """Turn the deploy of this version that ingest noticed within ``within`` of its
        deployed_at, with no deploy of another version between the two, into this posted
        one (source api, the earlier time, its environment if it had none); None if
        ingest noticed no such deploy."""

    @abc.abstractmethod
    async def record_new_version_deployment(self, deployment: Deployment) -> Deployment | None:
        """Insert a deploy unless one of the service's deploys already names this version
        (deployed or replaced); None if not inserted."""

    @abc.abstractmethod
    async def deployment_versions(self, service: str) -> tuple[Deployment | None, set[str]]:
        """The service's latest deploy and the versions its recent deploys name."""

    @abc.abstractmethod
    async def list_deployments(
        self, *, start: datetime, end: datetime, service: str | None = None, limit: int = 100,
    ) -> list[Deployment]:
        """Deploys between ``start`` and ``end`` (inclusive), newest first."""

    @abc.abstractmethod
    async def create_correction_window(self, window: CorrectionWindow) -> None: ...

    @abc.abstractmethod
    async def list_correction_windows(
        self, slo_id: str, ending_after: datetime | None = None,
    ) -> list[CorrectionWindow]: ...

    @abc.abstractmethod
    async def list_correction_windows_ending_after(self, ending_after: datetime) -> list[CorrectionWindow]: ...

    @abc.abstractmethod
    async def list_correction_windows_overlapping(
        self, slo_id: str, start: datetime, end: datetime,
    ) -> list[CorrectionWindow]:
        """The SLO's windows overlapping [start, end): starting before ``end`` and ending after
        ``start``, however long ago. Oldest first."""

    @abc.abstractmethod
    async def create_correction_window_if_free(self, window: CorrectionWindow) -> bool:
        """Save it unless it overlaps one of its SLO's, atomically: of two at once only one is
        saved. False, with nothing saved, when it overlaps."""

    @abc.abstractmethod
    async def delete_correction_window(self, slo_id: str, window_id: str, audit: AuditEntry) -> CorrectionWindow | None:
        """Delete this SLO's window for good and save ``audit``, the only record of it after this,
        in one transaction. Returns the window; None, with nothing saved, when it isn't there."""

    @abc.abstractmethod
    async def correction_window_overlaps(self, slo_id: str, start: datetime, end: datetime) -> bool: ...
