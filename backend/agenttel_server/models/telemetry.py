"""AgentTel enriched attributes -- the span attributes the platform reads.

The AgentTel SDK decorates every span with enriched attributes covering
baselines, topology, dependencies, SLO hints, deployment context, error
context, decision attributes, anomaly context, and GenAI context.

The names come from the SDK's registry (``attribute_registry.py``) and, where
OpenTelemetry has a convention, from that: ``gen_ai.*``, ``feature_flag.*``,
``user.id``, ``deployment.environment``, ``cloud.region``. Old names stay accepted
for one release, with a debug log when one is used (#172); keys defined in neither
aren't read. ``test_attribute_registry_guard.py`` holds the code to this.

This module provides ``AgentTelAttributes`` which can be constructed from
either a flat dict (simplified ingest) or an OTLP key-value list, making it
the single point of truth for attribute extraction.
"""

from __future__ import annotations

import json
import logging
import math

from pydantic import BaseModel

from agenttel_server.models.service import service_tier

logger = logging.getLogger(__name__)


def old_attribute_used(old: str, replacement: str) -> None:
    """Say that a sender still uses a name accepted only for this release."""
    logger.debug("Attribute %s is an old name; %s replaces it", old, replacement)


class AgentTelAttributes(BaseModel):
    """The attributes extracted from an SDK-instrumented span."""

    # Baselines
    baseline_latency_p50_ms: float | None = None
    baseline_latency_p99_ms: float | None = None
    baseline_error_rate: float | None = None
    baseline_throughput_rpm: float | None = None  # agenttel.baseline.throughput_rps x 60

    # Topology
    topology_tier: str | None = None  # agenttel.topology.tier, one the platform has (service_tier)
    topology_team: str | None = None
    topology_domain: str | None = None

    # Dependencies
    dependency_targets: list[str] = []  # agenttel.topology.dependencies
    # Per-dependency metrics: target -> {latency_ms, error_rate}
    dependency_metrics: dict[str, dict[str, float]] = {}

    # SLO hints, both from agenttel.slo.target
    slo_availability_target: float | None = None
    slo_latency_target_ms: float | None = None

    # Deployment
    deploy_version: str | None = None
    deploy_environment: str | None = None
    deploy_region: str | None = None

    # Feature flags (from feature_flag.*)
    feature_flags: list[str] = []
    feature_flag_variant: str | None = None

    # User context
    user_id: str | None = None

    # Error context
    error_category: str | None = None
    error_root_exception: str | None = None

    # Decision attributes (from agenttel.decision.*)
    decision_retryable: bool | None = None
    decision_idempotent: bool | None = None
    decision_fallback_available: bool | None = None
    decision_fallback_description: str | None = None
    decision_escalation_level: str | None = None
    decision_runbook_url: str | None = None

    # Anomaly context (from agenttel.anomaly.*)
    anomaly_detected: bool | None = None
    anomaly_pattern: str | None = None
    anomaly_score: float | None = None
    anomaly_z_score: float | None = None  # agenttel.anomaly.latency_z_score

    # GenAI context (from gen_ai.* and agenttel.genai.*)
    genai_system: str | None = None
    genai_model: str | None = None
    genai_input_tokens: int | None = None
    genai_output_tokens: int | None = None
    genai_tokens_total: int | None = None
    genai_cost_usd: float | None = None

    # Custom agenttel.* attrs not in a known prefix
    custom: dict[str, object] = {}

    @classmethod
    def from_span_attributes(cls, attrs: dict[str, object] | list[dict]) -> AgentTelAttributes:
        """Extract agenttel.* attributes from a flat dict or OTLP key-value list."""
        # Normalise OTLP key-value list [{key, value}, ...] to flat dict
        if isinstance(attrs, list):
            flat: dict[str, object] = {}
            for kv in attrs:
                if isinstance(kv, dict) and "key" in kv:
                    val = kv.get("value", {})
                    if isinstance(val, dict):
                        flat[kv["key"]] = (
                            val.get("stringValue")
                            or val.get("intValue")
                            or val.get("doubleValue")
                            or val.get("boolValue")
                            or val
                        )
                    else:
                        flat[kv["key"]] = val
            attrs = flat

        if not isinstance(attrs, dict):
            return cls()

        # A value that doesn't parse reads as missing: one bad attribute from a
        # client must not fail ingest or the derive pass.
        def _float(key: str) -> float | None:
            v = attrs.get(key)
            if v is None or isinstance(v, bool):
                return None
            try:
                return float(v)
            except (TypeError, ValueError):
                return None

        def _str(key: str) -> str | None:
            v = attrs.get(key)
            return str(v) if v is not None else None

        def _bool(key: str) -> bool | None:
            v = attrs.get(key)
            if isinstance(v, str):
                return {"true": True, "false": False}.get(v.strip().lower())
            return bool(v) if v is not None else None

        def _whole(v: float | None) -> int | None:
            return int(v) if v is not None and math.isfinite(v) else None

        def _int(key: str) -> int | None:
            return _whole(_float(key))

        def _list(key: str) -> list:
            # Telemetry stores return arrays as JSON text.
            v = attrs.get(key)
            if isinstance(v, str) and v.startswith("["):
                try:
                    v = json.loads(v)
                except ValueError:
                    return []
            return list(v) if isinstance(v, list) else []

        def _named(name: str, old: str) -> str:
            # The key to read: the old one only when it's all the sender sent.
            if attrs.get(name) in (None, "") and attrs.get(old) not in (None, ""):
                old_attribute_used(old, name)
                return old
            return name

        def _old_float(old: str, replacement: str) -> float | None:
            v = _float(old)
            if v is not None:
                old_attribute_used(old, replacement)
            return v

        # Dependencies: the SDK registry's agenttel.topology.dependencies (#188),
        # a JSON array of descriptors ({"name": ..., "type": ..., ...}) or, as
        # attributes.json words it, a comma-separated list of names. Plus the old
        # target list.
        dep_targets: list[object] = list(_list("agenttel.dependency.targets"))
        if dep_targets:
            old_attribute_used("agenttel.dependency.targets", "agenttel.topology.dependencies")
        topology_deps = attrs.get("agenttel.topology.dependencies")
        if isinstance(topology_deps, str) and not topology_deps.lstrip().startswith("["):
            declared: list = [name.strip() for name in topology_deps.split(",")]
        else:
            declared = _list("agenttel.topology.dependencies")
        for item in declared:
            name = item.get("name") if isinstance(item, dict) else item
            if isinstance(name, str) and name and name not in dep_targets:
                dep_targets.append(name)
        dep_metrics: dict[str, dict[str, float]] = {}
        for target in dep_targets:
            t = str(target)
            metrics: dict[str, float] = {}
            # The registry has no per-dependency keys: the calls measured from traces replace them.
            lat = _float(f"agenttel.dependency.{t}.latency_ms")
            err = _float(f"agenttel.dependency.{t}.error_rate")
            if lat is not None:
                metrics["latency_ms"] = lat
                old_attribute_used("agenttel.dependency.*.latency_ms", "the calls measured from traces")
            if err is not None:
                metrics["error_rate"] = err
                old_attribute_used("agenttel.dependency.*.error_rate", "the calls measured from traces")
            if metrics:
                dep_metrics[t] = metrics

        def _throughput_rpm() -> float | None:
            # The SDK registry sends requests per second; older senders sent per minute (#172).
            rps = _float("agenttel.baseline.throughput_rps")
            if rps is not None:
                return rps * 60.0
            return _old_float("agenttel.baseline.throughput_rpm", "agenttel.baseline.throughput_rps")

        # One registry key for both kinds of SLO: below 1 it's an availability target
        # (0.999), anything else a latency in ms. The SDK may name the kind later (#172).
        slo_target = _float("agenttel.slo.target")
        is_availability = slo_target is not None and slo_target < 1
        is_latency = slo_target is not None and slo_target >= 1

        # The old key held the fallback itself, or a flag.
        fallback_available = _bool("agenttel.decision.fallback_available")
        fallback_description = _str("agenttel.decision.fallback_description")
        if fallback_available is None and attrs.get("agenttel.decision.fallback") not in (None, ""):
            old_attribute_used("agenttel.decision.fallback", "agenttel.decision.fallback_available")
            fallback_available = _bool("agenttel.decision.fallback")
            if fallback_available is None:
                fallback_available = True
                fallback_description = fallback_description or _str("agenttel.decision.fallback")

        input_tokens = _int("gen_ai.usage.input_tokens")
        output_tokens = _int("gen_ai.usage.output_tokens")
        if input_tokens is not None or output_tokens is not None:
            tokens_total: int | None = (input_tokens or 0) + (output_tokens or 0)
        else:
            old_total = _old_float("agenttel.genai.tokens_total", "gen_ai.usage.input_tokens")
            tokens_total = _whole(old_total)

        # Feature flags
        flag = _str("feature_flag.key")
        flags = [flag] if flag else _list("agenttel.feature.flags")
        if flags and not flag:
            old_attribute_used("agenttel.feature.flags", "feature_flag.key")

        tier = _str("agenttel.topology.tier")

        # Collect custom agenttel.* attrs not in known prefixes. agenttel.capacity.* and
        # agenttel.user.* have no definition in the registry or OTel: they're on this
        # list to be left out, and nothing reads them.
        known_prefixes = {
            "agenttel.baseline.",
            "agenttel.topology.",
            "agenttel.dependency.",
            "agenttel.slo.",
            "agenttel.deploy.",
            "agenttel.deployment.",
            "agenttel.feature.",
            "agenttel.user.",
            "agenttel.error.",
            "agenttel.capacity.",
            "agenttel.decision.",
            "agenttel.anomaly.",
            "agenttel.genai.",
        }
        custom: dict[str, object] = {}
        for k, v in attrs.items():
            if k.startswith("agenttel.") and not any(k.startswith(p) for p in known_prefixes):
                custom[k] = v

        return cls(
            baseline_latency_p50_ms=_float("agenttel.baseline.latency_p50_ms"),
            baseline_latency_p99_ms=_float("agenttel.baseline.latency_p99_ms"),
            baseline_error_rate=_float("agenttel.baseline.error_rate"),
            baseline_throughput_rpm=_throughput_rpm(),
            topology_tier=service_tier(tier) if tier is not None else None,
            topology_team=_str("agenttel.topology.team"),
            topology_domain=_str("agenttel.topology.domain"),
            dependency_targets=[str(t) for t in dep_targets],
            dependency_metrics=dep_metrics,
            slo_availability_target=(
                slo_target if is_availability
                else _old_float("agenttel.slo.availability_target", "agenttel.slo.target")
            ),
            slo_latency_target_ms=(
                slo_target if is_latency
                else _old_float("agenttel.slo.latency_target_ms", "agenttel.slo.target")
            ),
            deploy_version=_str(_named("agenttel.deployment.version", "agenttel.deploy.version")),
            deploy_environment=(
                _str("deployment.environment.name")
                or _str(_named("deployment.environment", "agenttel.deploy.environment"))
            ),
            deploy_region=_str(_named("cloud.region", "agenttel.deploy.region")),
            feature_flags=[str(f) for f in flags],
            feature_flag_variant=_str("feature_flag.variant"),
            user_id=_str("user.id"),
            error_category=_str("agenttel.error.category"),
            error_root_exception=_str("agenttel.error.root_exception"),
            decision_retryable=_bool(_named("agenttel.decision.retryable", "agenttel.error.is_retryable")),
            decision_idempotent=_bool("agenttel.decision.idempotent"),
            decision_fallback_available=fallback_available,
            decision_fallback_description=fallback_description,
            decision_escalation_level=_str("agenttel.decision.escalation_level"),
            decision_runbook_url=_str("agenttel.decision.runbook_url"),
            anomaly_detected=_bool("agenttel.anomaly.detected"),
            anomaly_pattern=_str("agenttel.anomaly.pattern"),
            anomaly_score=_float("agenttel.anomaly.score"),
            anomaly_z_score=_float(_named("agenttel.anomaly.latency_z_score", "agenttel.anomaly.z_score")),
            genai_system=_str(_named("gen_ai.system", "agenttel.genai.system")),
            genai_model=_str(_named("gen_ai.request.model", "agenttel.genai.model")),
            genai_input_tokens=input_tokens,
            genai_output_tokens=output_tokens,
            genai_tokens_total=tokens_total,
            genai_cost_usd=_float("agenttel.genai.cost_usd"),
            custom=custom,
        )
