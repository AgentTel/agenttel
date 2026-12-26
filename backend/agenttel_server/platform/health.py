"""Composite service health scoring engine.

Computes a weighted health score (0-100) for each service by combining:
  - Error rate (30%)
  - Latency (25%)
  - Throughput stability (10%)
  - SLO compliance (20%)
  - Dependency health (15%)

Error rate, latency and throughput read the operations the service served, as its page and its SLOs
count it: those requests come into (``Operation.is_entry``), or every operation of a service that only
calls out. A served service's calls out aren't its requests, so a failing one lowers its health only as a
dependency does: dependency health is no better than its calls out's share that succeeded
(``failing_calls_out``), and says which they are.

A service with failing requests is never fully healthy: its score stops at MAX_WITH_FAILURES,
so it can't read 100 once rounded, however small the share that failed, and never rises above
the whole percentage of its requests that succeeded, so one where every request fails scores 0.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone

from pydantic import BaseModel, Field

from agenttel_server.data.storage import storage
from agenttel_server.models.service import Operation
from agenttel_server.platform.telemetry.server_values import operation_figure

# ---------------------------------------------------------------------------
# Weight configuration
# ---------------------------------------------------------------------------
WEIGHTS = {
    "error_rate": 0.30,
    "latency": 0.25,
    "throughput": 0.10,
    "slo_compliance": 0.20,
    "dependency_health": 0.15,
}

# Latency thresholds (p99 ms) by service tier
LATENCY_THRESHOLDS: dict[str, float] = {
    "critical": 500.0,
    "standard": 2000.0,
    "background": 2000.0,
}

# Maximum recursion depth for dependency health propagation
MAX_DEPENDENCY_DEPTH = 3

# The highest score a service with failing requests can have.
MAX_WITH_FAILURES = 99.0

# The span kinds of a call out of a service (OpenTelemetry's span kinds).
CALL_OUT_SPAN_KINDS = frozenset({"CLIENT", "PRODUCER"})


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------

class ComponentScore(BaseModel):
    """Score for a single health component."""

    name: str
    score: float  # 0.0 to 100.0
    weight: float  # contribution weight
    details: dict = Field(default_factory=dict)


class HealthScore(BaseModel):
    """Composite health score for a service."""

    service_name: str
    overall_score: float  # 0.0 to 100.0
    status: str  # healthy, warning, degraded, critical
    components: dict[str, ComponentScore]
    computed_at: str


# ---------------------------------------------------------------------------
# Scorer
# ---------------------------------------------------------------------------

def error_rate_score(error_rate: float) -> float:
    """The error part for an error rate: 100 - (error_rate * 1000), clamped to [0, 100]."""
    return round(max(0.0, min(100.0, 100.0 - error_rate * 1000.0)), 2)


def status_from_score(score: float) -> str:
    if score >= 90:
        return "healthy"
    if score >= 70:
        return "warning"
    if score >= 40:
        return "degraded"
    return "critical"


_status_from_score = status_from_score  # the name older callers import


def failure_cap(error_rate: float) -> float:
    """The highest score for a service whose requests failed at error_rate: MAX_WITH_FAILURES, and
    never above the whole percentage of its requests that succeeded (50% failed: 50; all: 0)."""
    succeeded = math.floor(round((1.0 - error_rate) * 100.0, 6))  # round first: 1 - 0.07 is 0.9299...
    return min(MAX_WITH_FAILURES, float(max(0, succeeded)))


def failed_share(ops: Sequence[Operation]) -> float:
    """The share of the operations' requests that failed, each operation weighed by its throughput;
    the mean of their error rates when none has any."""
    if not ops:
        return 0.0
    total_rpm = sum(op.throughput_rpm for op in ops)
    if total_rpm > 0:
        return sum(op.error_rate * op.throughput_rpm for op in ops) / total_rpm
    return sum(op.error_rate for op in ops) / len(ops)


def served_operations(ops: Sequence[Operation]) -> list[Operation]:
    """The operations a service's error rate, latency and throughput are scored on: those requests come
    into (``Operation.is_entry``), as the service page and its SLOs count what it served, or every one of
    a service that only calls out. Middleware and calls out inside a request aren't requests of their own."""
    entries = [op for op in ops if op.is_entry]
    return entries if entries else list(ops)


def failing_calls_out(ops: Sequence[Operation]) -> list[Operation]:
    """A service's calls out that are failing, when it serves requests: what its error rate leaves out.
    None for a service that only calls out, whose calls are already what its error rate scores."""
    if not any(op.is_entry for op in ops):
        return []
    return [op for op in ops if op.span_kind in CALL_OUT_SPAN_KINDS and op.error_rate > 0]


def overall_score(components: Mapping[str, ComponentScore], *, failing: bool, error_rate: float) -> float:
    """The weighted sum of the parts, clamped to [0, 100]. When requests failed, at most
    failure_cap(error_rate), error_rate being the share of the requests that failed."""
    overall = round(max(0.0, min(100.0, sum(c.score * c.weight for c in components.values()))), 2)
    return min(overall, failure_cap(error_rate)) if failing else overall


class ServiceHealthScorer:
    """Computes composite health scores for services."""

    # ------------------------------------------------------------------
    # Error Rate component
    # ------------------------------------------------------------------

    async def _score_error_rate(self, service_name: str) -> ComponentScore:
        """Score = 100 - (error_rate * 1000), clamped to [0, 100].

        Uses the average error_rate across the operations it served (``served_operations``).
        """
        ops = served_operations(await storage.get_operations(service_name))
        if not ops:
            return ComponentScore(
                name="error_rate",
                score=100.0,
                weight=WEIGHTS["error_rate"],
                details={"avg_error_rate": 0.0, "operations": 0},
            )

        total_error = sum(op.error_rate for op in ops)
        avg_error = total_error / len(ops)
        return ComponentScore(
            name="error_rate",
            score=error_rate_score(avg_error),
            weight=WEIGHTS["error_rate"],
            details={
                "avg_error_rate": round(avg_error, 6),
                "operations": len(ops),
            },
        )

    # ------------------------------------------------------------------
    # Latency component
    # ------------------------------------------------------------------

    async def _score_latency(self, service_name: str) -> ComponentScore:
        """Score = 100 * max(0, 1 - p99/threshold), on the highest of the operations' p99s.

        Threshold depends on service tier. Each p99 is the operation's as ``get_operations``
        gives it, the server's figure first, of the operations it served (``served_operations``). With
        none, there's nothing to judge: the score a service with no operations gets, as every part
        scores what it can't judge, and no p99.
        """
        svc = await storage.get_service(service_name)
        tier = svc.tier if svc else "standard"
        threshold = LATENCY_THRESHOLDS.get(tier, 2000.0)

        ops = served_operations(await storage.get_operations(service_name))
        p99s = [p99 for op in ops if (p99 := operation_figure(op, "latency_p99_ms")) is not None]
        if not p99s:
            return ComponentScore(
                name="latency",
                score=100.0,
                weight=WEIGHTS["latency"],
                details={"max_p99_ms": None, "threshold_ms": threshold, "tier": tier},
            )

        max_p99 = max(p99s)
        raw = 100.0 * max(0.0, 1.0 - max_p99 / threshold)
        score = max(0.0, min(100.0, raw))
        return ComponentScore(
            name="latency",
            score=round(score, 2),
            weight=WEIGHTS["latency"],
            details={
                "max_p99_ms": round(max_p99, 2),
                "threshold_ms": threshold,
                "tier": tier,
            },
        )

    # ------------------------------------------------------------------
    # Throughput stability component
    # ------------------------------------------------------------------

    async def _score_throughput(self, service_name: str) -> ComponentScore:
        """Score based on throughput stability.

        100 if within 20% of average across the operations it served (``served_operations``);
        decreases linearly to 0 as deviation grows to 100%.
        """
        ops = served_operations(await storage.get_operations(service_name))
        if not ops:
            return ComponentScore(
                name="throughput",
                score=100.0,
                weight=WEIGHTS["throughput"],
                details={"avg_rpm": 0.0, "operations": 0},
            )

        rpms = [op.throughput_rpm for op in ops]
        avg_rpm = sum(rpms) / len(rpms) if rpms else 0.0

        if avg_rpm == 0.0:
            # No traffic — cannot assess stability
            return ComponentScore(
                name="throughput",
                score=100.0,
                weight=WEIGHTS["throughput"],
                details={"avg_rpm": 0.0, "operations": len(ops)},
            )

        # Compute mean absolute deviation as percentage of average
        deviations = [abs(r - avg_rpm) / avg_rpm for r in rpms]
        avg_deviation = sum(deviations) / len(deviations)

        if avg_deviation <= 0.20:
            score = 100.0
        else:
            # Linear decrease from 100 at 20% deviation to 0 at 100% deviation
            score = max(0.0, 100.0 * (1.0 - (avg_deviation - 0.20) / 0.80))

        return ComponentScore(
            name="throughput",
            score=round(score, 2),
            weight=WEIGHTS["throughput"],
            details={
                "avg_rpm": round(avg_rpm, 2),
                "avg_deviation_pct": round(avg_deviation * 100, 2),
                "operations": len(ops),
            },
        )

    # ------------------------------------------------------------------
    # SLO Compliance component
    # ------------------------------------------------------------------

    async def _score_slo_compliance(self, service_name: str) -> ComponentScore:
        """Score = average of min(budget_remaining * 100, 100) across SLOs."""
        slos = await storage.list_slos(service_name)
        if not slos:
            return ComponentScore(
                name="slo_compliance",
                score=100.0,
                weight=WEIGHTS["slo_compliance"],
                details={"slo_count": 0, "message": "no SLOs defined"},
            )

        scores = []
        budgets_info = []
        for slo in slos:
            budget = await storage.get_slo_budget(slo.id)
            if budget:
                s = min(budget.budget_remaining * 100.0, 100.0)
                scores.append(s)
                budgets_info.append({
                    "slo_id": slo.id,
                    "budget_remaining": budget.budget_remaining,
                    "score": round(s, 2),
                })
            # If no budget exists for an SLO, we skip it (no data yet)

        if not scores:
            return ComponentScore(
                name="slo_compliance",
                score=100.0,
                weight=WEIGHTS["slo_compliance"],
                details={"slo_count": len(slos), "message": "no budgets computed yet"},
            )

        avg_score = sum(scores) / len(scores)
        return ComponentScore(
            name="slo_compliance",
            score=round(avg_score, 2),
            weight=WEIGHTS["slo_compliance"],
            details={
                "slo_count": len(slos),
                "budgets": budgets_info,
            },
        )

    # ------------------------------------------------------------------
    # Dependency Health component
    # ------------------------------------------------------------------

    async def _score_dependency_health(
        self, service_name: str, visited: set[str] | None = None, depth: int = 0
    ) -> ComponentScore:
        """The dependencies' health (``_score_dependency_services``), no better than what the service's
        failing calls out allow (``failing_calls_out``): the share of their calls that succeeded, scored as
        an error rate is, and named in ``details``."""
        component = await self._score_dependency_services(service_name, visited, depth)
        failing = failing_calls_out(await storage.get_operations(service_name))
        if not failing:
            return component
        calls_score = error_rate_score(failed_share(failing))
        return component.model_copy(update={
            "score": round(min(component.score, calls_score), 2),
            "details": {
                **component.details,
                "failing_calls_out": [
                    {"operation": op.name, "error_rate": round(op.error_rate, 6)} for op in failing
                ],
            },
        })

    async def _score_dependency_services(
        self, service_name: str, visited: set[str] | None = None, depth: int = 0
    ) -> ComponentScore:
        """Average health score of upstream dependencies (recursive, max depth 3)."""
        if visited is None:
            visited = set()

        visited.add(service_name)

        svc = await storage.get_service(service_name)
        if not svc or not svc.dependencies:
            return ComponentScore(
                name="dependency_health",
                score=100.0,
                weight=WEIGHTS["dependency_health"],
                details={"dependency_count": 0, "message": "no dependencies"},
            )

        dep_scores: list[float] = []
        dep_details: list[dict] = []

        for dep in svc.dependencies:
            target = dep.target
            if target in visited:
                # Cycle detected — skip
                dep_details.append({"target": target, "skipped": "cycle_detected"})
                continue

            if depth >= MAX_DEPENDENCY_DEPTH:
                # Max depth reached — use a neutral score
                dep_scores.append(70.0)
                dep_details.append({"target": target, "score": 70.0, "note": "max_depth"})
                continue

            # Recursively compute the dependency's overall score
            dep_health = await self._compute_score_recursive(
                target, visited=set(visited), depth=depth + 1
            )
            dep_scores.append(dep_health.overall_score)
            dep_details.append({"target": target, "score": dep_health.overall_score})

        if not dep_scores:
            return ComponentScore(
                name="dependency_health",
                score=100.0,
                weight=WEIGHTS["dependency_health"],
                details={
                    "dependency_count": len(svc.dependencies),
                    "dependencies": dep_details,
                    "message": "all dependencies skipped (cycles)",
                },
            )

        avg = sum(dep_scores) / len(dep_scores)
        return ComponentScore(
            name="dependency_health",
            score=round(avg, 2),
            weight=WEIGHTS["dependency_health"],
            details={
                "dependency_count": len(svc.dependencies),
                "dependencies": dep_details,
            },
        )

    # ------------------------------------------------------------------
    # Composite score
    # ------------------------------------------------------------------

    async def _compute_score_recursive(
        self, service_name: str, visited: set[str] | None = None, depth: int = 0
    ) -> HealthScore:
        """Internal recursive computation (used by dependency traversal)."""
        svc = await storage.get_service(service_name)
        if svc is None:
            now = datetime.now(timezone.utc).isoformat()
            return HealthScore(
                service_name=service_name,
                overall_score=0.0,
                status="critical",
                components={},
                computed_at=now,
            )

        error_comp = await self._score_error_rate(service_name)
        latency_comp = await self._score_latency(service_name)
        throughput_comp = await self._score_throughput(service_name)
        slo_comp = await self._score_slo_compliance(service_name)
        dep_comp = await self._score_dependency_health(service_name, visited, depth)

        components = {
            "error_rate": error_comp,
            "latency": latency_comp,
            "throughput": throughput_comp,
            "slo_compliance": slo_comp,
            "dependency_health": dep_comp,
        }

        ops = served_operations(await storage.get_operations(service_name))
        failing = any(op.error_rate > 0 for op in ops)
        overall = overall_score(components, failing=failing, error_rate=failed_share(ops))
        status = status_from_score(overall)
        now = datetime.now(timezone.utc).isoformat()

        return HealthScore(
            service_name=service_name,
            overall_score=overall,
            status=status,
            components=components,
            computed_at=now,
        )

    async def compute_score(self, service_name: str) -> HealthScore:
        """Compute composite health score for a service."""
        return await self._compute_score_recursive(service_name)

    async def compute_all_scores(self) -> dict[str, HealthScore]:
        """Compute health scores for all registered services."""
        services = await storage.list_services()
        result: dict[str, HealthScore] = {}
        for svc in services:
            result[svc.name] = await self.compute_score(svc.name)
        return result


# Singleton
health_scorer = ServiceHealthScorer()
