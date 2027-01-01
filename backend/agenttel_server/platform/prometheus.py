"""Platform metrics for Prometheus.

    GET /metrics on each process's own port: 8000 (backend) and 4318 (ingest), both bound
    to loopback by compose and never routed by a reverse proxy. Containers that join
    compose's agenttel-otlp network reach ingest's too. No tenant labels.

    PROMETHEUS_MULTIPROC_DIR set (compose: a tmpfs) ──▶ every uvicorn worker writes its
        samples there and /metrics adds them up across workers
    unset ──▶ this process's own registry

    ingest ...... requests by route and code, request duration, spans by outcome, shed
                  requests, in-flight, store write latency, ingest-key lookups
    worker ...... derive and aggregate pass duration and last success (lag = now − that); per
                  agent, its last cycle that worked, most failures in a row and tenants paused,
                  its cycles by outcome and their duration, each phase's duration, how late its
                  scheduled cycles start and how many overran their interval, its LLM fallbacks by
                  reason, its requests waiting for a person and the tenants it has been silent for
                  (agents/deadman.py)
    any role .... telemetry store errors (unavailable, over a limit); channel sends by channel type and
                  outcome, and each type's last delivered send (platform/delivery_telemetry.py)
"""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from contextlib import contextmanager

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
    multiprocess,
)

# Fixed route labels: anything else would let clients create series.
INGEST_ROUTES = ("/v1/traces", "/v1/logs", "/v1/metrics", "/api/ingest/spans")

INGEST_REQUESTS = Counter(
    "agenttel_ingest_requests_total", "Ingest requests by route and HTTP status", ["route", "code"],
)
INGEST_REQUEST_SECONDS = Histogram(
    "agenttel_ingest_request_seconds", "Ingest request duration in this process (not shed ones)", ["route"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
)
INGEST_SHED = Counter(
    "agenttel_ingest_shed_total", "Ingest requests answered 503 at the in-flight cap", ["route"],
)
INGEST_IN_FLIGHT = Gauge(
    "agenttel_ingest_in_flight", "Ingest requests being handled", multiprocess_mode="livesum",
)
INGEST_SPANS = Counter(
    "agenttel_ingest_spans_total",
    "Spans by what ingest did with them (accepted, rejected, truncated, renamed)", ["outcome"],
)
INGEST_KEY_LOOKUPS = Counter(
    "agenttel_ingest_key_lookups_total",
    "Ingest key checks: cached, database, last_known (the IP was throttled but the key worked "
    "recently), throttled (per-IP failure limit) or error (Postgres didn't answer)", ["result"],
)
STORE_WRITE_SECONDS = Histogram(
    "agenttel_telemetry_store_write_seconds", "Telemetry store write latency", ["signal"],
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
)
STORE_ERRORS = Counter(
    "agenttel_telemetry_store_errors_total",
    "Telemetry store calls that failed: unavailable, or query_limit (over its time or memory limits)",
    ["kind"],
)
PASS_SECONDS = Histogram(
    "agenttel_background_pass_seconds", "Worker background pass duration", ["name"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0),
)
PASS_LAST_SUCCESS = Gauge(
    "agenttel_background_pass_last_success_timestamp_seconds",
    "When each worker background pass last ran to the end (Unix time)", ["name"], multiprocess_mode="max",
)

# Channel sends, per channel type and how each send ended after its retries (platform/delivery_telemetry.py):
# delivered, or the problem that stopped it (DeliveryProblem, a fixed set).
CHANNEL_SENDS = Counter(
    "agenttel_channel_sends_total",
    "Sends to notification channels, after their retries: delivered, or the problem that stopped them",
    ["channel_type", "outcome"],
)
CHANNEL_LAST_SUCCESS = Gauge(
    "agenttel_channel_last_success_timestamp_seconds",
    "When a send to each channel type was last delivered (Unix time)", ["channel_type"], multiprocess_mode="max",
)

# Per agent, across tenants (agents/breaker.py)
AGENT_LAST_SUCCESS = Gauge(
    "agenttel_agent_last_success_timestamp_seconds",
    "When a cycle of each agent last worked, for any tenant (Unix time)", ["agent"], multiprocess_mode="max",
)
AGENT_CONSECUTIVE_FAILURES = Gauge(
    "agenttel_agent_consecutive_failures",
    "Each agent's most failed cycles in a row, over its tenants", ["agent"], multiprocess_mode="max",
)
AGENT_TENANTS_PAUSED = Gauge(
    "agenttel_agent_tenants_paused",
    "Tenants each agent is paused for by its cycle breaker (0 = running for all)", ["agent"], multiprocess_mode="max",
)

# Per agent, its cycles (platform/agent_cycle.py): failures are outcome="error"
AGENT_CYCLES = Counter(
    "agenttel_agent_cycles_total",
    "Agent cycles by how they ended: ok, llm_fallback, budget_exhausted, refused or error", ["agent", "outcome"],
)
AGENT_CYCLE_SECONDS = Histogram(
    "agenttel_agent_cycle_seconds", "Agent cycle duration, over every tenant's cycles", ["agent"],
    buckets=(0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0),
)
AGENT_PHASE_SECONDS = Histogram(
    "agenttel_agent_phase_seconds", "Agent cycle phase duration, over every tenant's cycles", ["agent", "phase"],
    buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0),
)
# The scheduler's (agents/scheduler.py): one task runs every agent for every tenant in turn
AGENT_CYCLE_LAG_SECONDS = Histogram(
    "agenttel_agent_cycle_lag_seconds", "How long after its interval was up a scheduled cycle started", ["agent"],
    buckets=(0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0, 600.0),
)
AGENT_CYCLES_OVER_INTERVAL = Counter(
    "agenttel_agent_cycles_over_interval_total", "Scheduled cycles that took longer than their interval", ["agent"],
)
AGENT_LLM_FALLBACKS = Counter(
    "agenttel_agent_llm_fallbacks_total",
    "LLM calls an agent's rules answered in place of: error (the call failed), invalid_reply (it didn't fit "
    "the schema) or budget (the token budget was spent; once per cycle)", ["agent", "reason"],
)
AGENT_APPROVALS_PENDING = Gauge(
    "agenttel_agent_approvals_pending",
    "Requests of each agent waiting for a person, over its tenants", ["agent"], multiprocess_mode="max",
)
AGENT_TENANTS_SILENT = Gauge(
    "agenttel_agent_tenants_silent",
    "Tenants an agent runs for that have had no cycle work for AGENT_DEADMAN_INTERVALS of its intervals",
    ["agent"], multiprocess_mode="max",
)


def route_label(path: str) -> str:
    return path if path in INGEST_ROUTES else "other"


@contextmanager
def background_pass(name: str) -> Iterator[None]:
    """Time one pass of a worker loop; a pass that raises isn't counted as run."""
    started = time.perf_counter()
    yield
    PASS_SECONDS.labels(name).observe(time.perf_counter() - started)
    PASS_LAST_SUCCESS.labels(name).set(time.time())


def process_exited() -> None:
    """Drop this process's live gauges from the shared directory (graceful shutdown)."""
    if os.environ.get("PROMETHEUS_MULTIPROC_DIR"):
        multiprocess.mark_process_dead(os.getpid())


def render() -> tuple[bytes, str]:
    """The exposition text, added up across workers when they share a multiprocess directory."""
    if os.environ.get("PROMETHEUS_MULTIPROC_DIR"):
        registry = CollectorRegistry()
        multiprocess.MultiProcessCollector(registry)
        return generate_latest(registry), CONTENT_TYPE_LATEST
    return generate_latest(), CONTENT_TYPE_LATEST
