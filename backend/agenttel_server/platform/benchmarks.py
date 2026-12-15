"""Industry SRE/SLO benchmarks for contextualizing agent proposals.

Sources:
- Google SRE Book: Embracing Risk, Service Level Objectives
- Google SRE Workbook: Alerting on SLOs (multi-window burn rate)
- AWS Service Level Agreements (EC2, EBS, SES)
- Stripe BFCM engineering targets
"""

from __future__ import annotations

from typing import Any

from agenttel_server.models.slo import DEFAULT_LATENCY_OBJECTIVE

AVAILABILITY_BENCHMARKS: dict[str, dict] = {
    "critical": {
        "label": "Critical (Payment, Auth, Core Data)",
        "recommended": 0.9999,
        "range": {"min": 0.999, "typical": 0.9999, "aspirational": 0.99999},
        "references": [
            "AWS EC2/EBS SLA: 99.99%",
            "Stripe BFCM target: 99.999%",
            "Google Compute Engine SLA: 99.95%",
        ],
    },
    "standard": {
        "label": "Standard (API, Web, User-Facing)",
        "recommended": 0.999,
        "range": {"min": 0.995, "typical": 0.999, "aspirational": 0.9995},
        "references": [
            "Google Apps for Work SLA: 99.9%",
            "AWS SES/Pinpoint SLA: 99.9%",
            "Most SaaS platforms: 99.9%",
        ],
    },
    "background": {
        "label": "Background (Batch, Analytics, Internal)",
        "recommended": 0.99,
        "range": {"min": 0.95, "typical": 0.99, "aspirational": 0.999},
        "references": [
            "Batch/analytics systems: 95-99%",
            "Internal tools: 99% typical",
        ],
    },
}

LATENCY_BENCHMARKS: dict[str, dict] = {
    "api_rest": {
        "label": "REST API Endpoints",
        "p99_ms": {"excellent": 100, "good": 250, "acceptable": 500, "degraded": 1000},
        "references": [
            "Google SRE: 99% of Get RPCs < 100ms",
            "E-commerce checkout P99: < 500ms",
        ],
    },
    "database_query": {
        "label": "Database Queries",
        "p99_ms": {"excellent": 10, "good": 50, "acceptable": 100, "degraded": 500},
        "references": [
            "PostgreSQL indexed queries: P99 5-50ms",
        ],
    },
    "external_api": {
        "label": "External API Calls (Stripe, SendGrid)",
        "p99_ms": {"excellent": 500, "good": 1000, "acceptable": 2000, "degraded": 5000},
        "references": [
            "Payment processors: P99 500ms-2s",
            "Email/SMS APIs: P99 1-3s",
        ],
    },
    "cache_lookup": {
        "label": "Cache Lookups (Redis, Memcached)",
        "p99_ms": {"excellent": 1, "good": 2, "acceptable": 5, "degraded": 10},
        "references": [
            "Redis: 99% of requests < 1.5ms",
        ],
    },
    "background_job": {
        "label": "Background / Async Jobs",
        "p99_ms": {"excellent": 5000, "good": 15000, "acceptable": 30000, "degraded": 60000},
        "references": [
            "Queue processing: < 30s for near-real-time",
        ],
    },
}

BURN_RATE_THRESHOLDS: list[dict] = [
    {
        "min": 0,
        "max": 1.0,
        "status": "healthy",
        "label": "Within Budget",
        "color": "green",
        "action": "none",
    },
    {
        "min": 1.0,
        "max": 2.0,
        "status": "elevated",
        "label": "Elevated",
        "color": "yellow",
        "action": "monitor",
    },
    {
        "min": 2.0,
        "max": 6.0,
        "status": "warning",
        "label": "Warning",
        "color": "orange",
        "action": "ticket",
    },
    {
        "min": 6.0,
        "max": 14.4,
        "status": "danger",
        "label": "Danger",
        "color": "red",
        "action": "page",
    },
    {
        "min": 14.4,
        "max": 999999,
        "status": "critical",
        "label": "Critical",
        "color": "red",
        "action": "page_immediately",
    },
]

BURN_RATE_ALERT_WINDOWS: list[dict] = [
    {
        "severity": "critical",
        "action": "page",
        "long_window_hours": 1,
        "short_window_minutes": 5,
        "burn_rate": 14.4,
        "budget_consumed_pct": 2.0,
        "description": "Exhausts 30-day budget in ~50 hours",
    },
    {
        "severity": "high",
        "action": "page",
        "long_window_hours": 6,
        "short_window_minutes": 30,
        "burn_rate": 6.0,
        "budget_consumed_pct": 5.0,
        "description": "Exhausts 30-day budget in ~5 days",
    },
    {
        # The Workbook's third pair: a slow burn worth a ticket.
        "severity": "medium",
        "action": "ticket",
        "long_window_hours": 24,
        "short_window_minutes": 120,
        "burn_rate": 3.0,
        "budget_consumed_pct": 10.0,
        "description": "Exhausts 30-day budget in ~10 days",
    },
    {
        "severity": "medium",
        "action": "ticket",
        "long_window_hours": 72,
        "short_window_minutes": 360,
        "burn_rate": 1.0,
        "budget_consumed_pct": 10.0,
        "description": "Budget at exactly sustainable rate",
    },
]

# Downtime each target allows in 30 days, the default SLO window, rounded down.
NINES_TABLE: list[dict] = [
    {"label": "2 nines", "pct": 99.0, "target": 0.99, "downtime_month": "7h 12m"},
    {"label": "2.5 nines", "pct": 99.5, "target": 0.995, "downtime_month": "3h 36m"},
    {"label": "3 nines", "pct": 99.9, "target": 0.999, "downtime_month": "43m 12s"},
    {"label": "3.5 nines", "pct": 99.95, "target": 0.9995, "downtime_month": "21m 36s"},
    {"label": "4 nines", "pct": 99.99, "target": 0.9999, "downtime_month": "4m 19s"},
    {"label": "5 nines", "pct": 99.999, "target": 0.99999, "downtime_month": "25s"},
]

SLO_FRAMEWORKS: dict[str, dict] = {
    "golden_signals": {
        "name": "Four Golden Signals",
        "origin": "Google SRE Book (2016)",
        "best_for": "User-facing request-driven systems",
        "signals": ["Latency", "Traffic", "Errors", "Saturation"],
    },
    "red_method": {
        "name": "RED Method",
        "origin": "Tom Wilkie (Grafana/Weaveworks)",
        "best_for": "Microservices",
        "signals": ["Rate", "Errors", "Duration"],
    },
    "use_method": {
        "name": "USE Method",
        "origin": "Brendan Gregg (Netflix)",
        "best_for": "Infrastructure and hardware resources",
        "signals": ["Utilization", "Saturation", "Errors"],
    },
}

SERVICE_TIER_DEFAULTS: dict[str, dict] = {
    "critical": {
        "availability_target": 0.9999,
        "latency_p99_ms": 200,
        "window_days": 30,
        "burn_rate_page_threshold": 14.4,
        "burn_rate_ticket_threshold": 2.0,
        "recommended_framework": "golden_signals",
    },
    "standard": {
        "availability_target": 0.999,
        "latency_p99_ms": 500,
        "window_days": 30,
        "burn_rate_page_threshold": 14.4,
        "burn_rate_ticket_threshold": 2.0,
        "recommended_framework": "red_method",
    },
    "background": {
        "availability_target": 0.99,
        "latency_p99_ms": 5000,
        "window_days": 30,
        "burn_rate_page_threshold": 14.4,
        "burn_rate_ticket_threshold": 2.0,
        "recommended_framework": "use_method",
    },
}


# The windows an SLO can have (POST and PATCH /api/slos, composites).
VALID_WINDOW_DAYS = (7, 28, 30, 90)
# Below this a p99 over the target can overflow; no real latency target is this small.
MIN_LATENCY_TARGET_MS = 0.001

# What an SLO can be set to: definition.check_definition enforces these, and forms read them from
# /benchmarks. Objectives are fractions. Latency stops at 99.9%, where a budget needs 5,000
# requests a window to hold 5 slow ones. 90% is the Workbook's own example, though the fastest
# alert row can't fire below 93.06%, which the burn table shows.
# How far the SLO agent raises a proposed latency threshold to leave half the budget (agents/slo/agent.py).
# These two numbers are ours: the guides give the idea, not the figures. The SRE Book, ch. 4: "It's
# better to start with a loose target that you tighten", and don't adopt values without reflection.
# The Workbook, ch. 2: current performance can be a starting point if you iterate, on an SLO that's
# possible to meet "under normal circumstances". So the raise reads normal hours, and a person approves.
# Past this many times the normal p99, a raise would hide the requests the SLO is there to see.
PROPOSAL_RAISE_CAP_X_NORMAL_P99 = 2.0
# Hourly p99s the cap's normal needs when no baseline is known, counting every hour with one. A slow
# first 60 minutes touches at most 2 clock hours, all of one and part of the next unless it began on the
# hour, so it can't be the median of 5; of fewer it can. The Workbook (ch. 2) bases a target on measured
# SLIs over weeks, so a new operation waiting about 5 hours for its latency proposal costs little.
PROPOSAL_MIN_NORMAL_HOURS = 5
# Under this many bad requests allowed over the baseline, a share can't be told from a blip.
PROPOSAL_MIN_ALLOWED_BAD = 5.0

SLO_RULES: dict[str, Any] = {
    "window_days": list(VALID_WINDOW_DAYS),
    "availability_target": {"min": 0.90, "max": 0.99999},
    "latency_threshold_min_ms": MIN_LATENCY_TARGET_MS,
    "latency_objective": {"min": 0.90, "max": 0.999, "default": DEFAULT_LATENCY_OBJECTIVE},
}


def get_all_benchmarks() -> dict:
    """Return all benchmark data for the frontend."""
    return {
        "availability": AVAILABILITY_BENCHMARKS,
        "latency": LATENCY_BENCHMARKS,
        "burn_rate_thresholds": BURN_RATE_THRESHOLDS,
        "burn_rate_alert_windows": BURN_RATE_ALERT_WINDOWS,
        "nines_table": NINES_TABLE,
        "frameworks": SLO_FRAMEWORKS,
        "tier_defaults": SERVICE_TIER_DEFAULTS,
        "slo_rules": SLO_RULES,
    }
