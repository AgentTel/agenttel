"""Service and operation models."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field

# Span kinds that are never a request into the service: work inside it (INTERNAL)
# and calls out of it (CLIENT, PRODUCER). SERVER, CONSUMER and an unknown kind
# (UNSPECIFIED, or an operation discovered before kinds were recorded) can be.
NON_ENTRY_SPAN_KINDS = frozenset({"INTERNAL", "CLIENT", "PRODUCER"})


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
        """Whether requests come into the service here, so it can have an SLO (#187)."""
        return self.span_kind not in NON_ENTRY_SPAN_KINDS


class Dependency(BaseModel):
    """A dependency relationship between services."""

    source: str  # calling service
    target: str  # called service
    operation: str | None = None  # specific operation if known
    avg_latency_ms: float = 0.0  # declared by the SDK (agenttel.dependency.*)
    error_rate: float = 0.0  # declared by the SDK
    # The SDK or discovery declared this edge. False: only ever measured from traces,
    # so it leaves the topology a day after its last call (api/topology.py).
    declared: bool = True
    # Measured from traces by the worker's derive pass (#188): calls over the last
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
