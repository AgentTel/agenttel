"""Service and operation models."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

# Span kinds that are never a request into the service: work inside it (INTERNAL)
# and calls out of it (CLIENT, PRODUCER). SERVER, CONSUMER and an unknown kind
# (UNSPECIFIED, or an operation discovered before kinds were recorded) can be.
NON_ENTRY_SPAN_KINDS = frozenset({"INTERNAL", "CLIENT", "PRODUCER"})
# The one of those whose root is work the service started itself, as a scheduled job's run: nothing
# called it. It counts beside what a key served, but never says that the key serves anything: a missing
# parent is also what lost trace context or a background thread leaves. A CLIENT or PRODUCER span
# describes a call out, with a parent or without (OpenTelemetry's span kinds).
ENTRY_ROOT_SPAN_KIND = "INTERNAL"


def is_deciding_span(span_kind: str) -> bool:
    """Whether a span is a request the service served: a SERVER, CONSUMER or unknown kind, with a parent
    or without. Only these decide that a key (an operation, or a service read whole) has entry spans, so
    that its SLI counts only those (``is_entry_span``). Only a span's kind decides, never a missing
    parent. The stores' SQL says the same (``tests/telemetry_store``)."""
    return span_kind not in NON_ENTRY_SPAN_KINDS


def is_entry_span(span_kind: str, parent_span_id: str | None) -> bool:
    """Whether a key that has deciding spans counts this one: a deciding span, or an INTERNAL root, as a
    scheduled job's run inside a serving service. Never a CLIENT or PRODUCER span, or an INTERNAL child.
    A key with no deciding spans counts all its spans. The stores' SQL says the same."""
    return is_deciding_span(span_kind) or (span_kind == ENTRY_ROOT_SPAN_KIND and not parent_span_id)

# The SDK's tiers the platform has no targets for. They'd fall through to standard's.
_TIER_ALIASES = {"internal": "background", "experimental": "background"}


def service_tier(tier: str) -> str:
    """The platform's name for a tier the SDK sent: critical, standard or background."""
    key = tier.strip().lower()
    return _TIER_ALIASES.get(key, key)


class Operation(BaseModel):
    """A single API operation discovered from telemetry."""

    name: str  # e.g. "POST /api/payments"
    service_name: str
    latency_p50_ms: float = 0.0
    latency_p99_ms: float = 0.0
    error_rate: float = 0.0  # 0.0 to 1.0
    throughput_rpm: float = 0.0
    last_seen: datetime | None = None

    # Decision attributes (from agenttel.decision.*)
    retryable: bool = False
    idempotent: bool = False
    fallback_available: bool = False
    escalation_level: str = "standard"
    runbook_url: str | None = None

    # The span kind it was discovered from (OTel names: SERVER, CLIENT, ...);
    # "" for operations discovered before kinds were recorded.
    span_kind: str = ""

    @property
    def is_entry(self) -> bool:
        """Whether requests come into the service here, so it can have an SLO."""
        return self.span_kind not in NON_ENTRY_SPAN_KINDS


class Dependency(BaseModel):
    """A dependency relationship between services."""

    source: str  # calling service
    target: str  # called service
    operation: str | None = None  # specific operation if known
    avg_latency_ms: float = 0.0  # declared by a sender (old keys, agenttel.dependency.*)
    error_rate: float = 0.0  # declared by a sender
    # The SDK or discovery declared this edge. False: only ever measured from traces,
    # so it leaves the topology a day after its last call (api/topology.py).
    declared: bool = True
    # Measured from traces by the worker's derive pass: calls over the last
    # window_seconds, as of measured_at. None until a trace showed this edge.
    kind: str | None = None  # "service", or a leaf's "database", "messaging" or "external"
    calls: float | None = None
    errors: float | None = None
    p50_ms: float | None = None
    p99_ms: float | None = None
    window_seconds: float | None = None
    measured_at: datetime | None = None


class ServiceSightings(BaseModel):
    """When a tenant's services were first and last seen sending telemetry.

    Ingest records a service the first time a span names it, so ``first_seen``
    is when the tenant's first span arrived; ``last_seen`` follows the latest
    span to within about a minute.
    """

    first_service: str | None = None
    first_seen: datetime | None = None
    last_seen: datetime | None = None


class Service(BaseModel):
    """A discovered service with its operations and dependencies."""

    name: str
    tier: str = "standard"  # "critical", "standard", "background"
    operations: list[Operation] = Field(default_factory=list)
    dependencies: list[Dependency] = Field(default_factory=list)
    first_seen: datetime | None = None
    last_seen: datetime | None = None
    metadata: dict[str, str] = Field(default_factory=dict)

    # Organization attributes (from agenttel.topology.*)
    team: str | None = None
    domain: str | None = None

    # The status the worker last recorded (the worst of its SLOs', or "no_slo") and when
    # it last changed (platform/service_summary.py). Never written by an API read.
    status: str | None = None
    status_since: datetime | None = None

    @field_validator("tier")
    @classmethod
    def _platform_tier(cls, tier: str) -> str:
        """A row saved before internal and experimental read as background reads the same."""
        return service_tier(tier)


# A service's status: the worst of its SLOs' (platform/slo/status.py), or no_slo.
SERVICE_STATUSES = ("breached", "at_risk", "stale", "healthy", "warming_up", "no_data", "no_slo")


class HealthComponent(BaseModel):
    """One part of the health score: its score (0-100) and its weight in the total."""

    score: float
    weight: float


class ServiceSummary(BaseModel):
    """One service over a time range: the same status and numbers on every page.

    ``status`` is now (from the saved SLO budgets); the numbers cover [from, to).
    With no requests in the range, ``requests_per_second`` is 0 and the rates and
    percentiles are None. All of them are None when the telemetry store can't answer.
    """

    model_config = ConfigDict(populate_by_name=True)

    name: str
    status: str
    status_since: datetime | None = None
    from_: datetime = Field(alias="from")
    to: datetime
    window: str | None = None
    requests_per_second: float | None
    error_rate: float | None  # errors ÷ requests over the range (request-weighted)
    p50_ms: float | None
    p99_ms: float | None
    health_score: float | None = None
    health_components: dict[str, HealthComponent] = Field(default_factory=dict)
    slo_counts: dict[str, int] = Field(default_factory=dict)  # by SLO status, zeros left out
    pending_proposals: int = 0
    last_seen: datetime | None = None


class StatusSlice(BaseModel):
    """One slice of a service's status history: the worst status of its SLOs in it, and which of
    them are at it."""

    start: datetime  # the store's bucket, clipped to the range
    end: datetime
    status: str
    # The SLOs at the slice's status, fastest burn first (no burn last; ties in the order they were
    # created). Empty for no_slo.
    slo_ids: list[str]
    bucket_start: datetime  # the store's bucket, not clipped: [bucket_start, bucket_start + step)
    bucket_end: datetime


class ServiceStatusHistory(BaseModel):
    """A service's status over a range, slice by slice, and the share of time in each status."""

    model_config = ConfigDict(populate_by_name=True)

    service_name: str
    from_: datetime = Field(alias="from")
    to: datetime
    # The plan the slices were read with: the now it planned against, the store's step (the range
    # over the slices asked for, rounded up to its resolution) and its resolution.
    as_of: datetime
    step_seconds: int
    resolution_seconds: int
    segments: list[StatusSlice]
    summary: dict[str, float]  # "<status>_pct" for every status in SERVICE_STATUSES but stale
