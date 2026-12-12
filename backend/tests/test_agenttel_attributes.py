"""AgentTelAttributes reads what clients send and what telemetry stores return."""

from __future__ import annotations

import logging

import pytest

from agenttel_server.models.attribute_registry import ATTRIBUTE_TYPES
from agenttel_server.models.service import Service, service_tier
from agenttel_server.models.telemetry import AgentTelAttributes


def test_arrays_read_back_as_json_text_are_parsed():
    # Stores return arrays as JSON text.
    tel = AgentTelAttributes.from_span_attributes({
        "agenttel.dependency.targets": '["postgres","redis"]',
        "agenttel.dependency.postgres.latency_ms": 12.5,
        "agenttel.feature.flags": '["new-checkout"]',
    })
    assert tel.dependency_targets == ["postgres", "redis"]
    assert tel.dependency_metrics == {"postgres": {"latency_ms": 12.5}}
    assert tel.feature_flags == ["new-checkout"]


def test_arrays_as_sent_still_work_and_bad_text_reads_as_empty():
    assert AgentTelAttributes.from_span_attributes(
        {"agenttel.dependency.targets": ["postgres"]},
    ).dependency_targets == ["postgres"]
    assert AgentTelAttributes.from_span_attributes(
        {"agenttel.dependency.targets": "[not json"},
    ).dependency_targets == []


def test_values_that_dont_parse_read_as_missing():
    tel = AgentTelAttributes.from_span_attributes({
        "agenttel.baseline.latency_p99_ms": "fast",
        "agenttel.baseline.error_rate": "0.02",
        "gen_ai.usage.input_tokens": "many",
        "agenttel.anomaly.detected": "false",
        "agenttel.anomaly.score": True,
    })
    assert tel.baseline_latency_p99_ms is None
    assert tel.baseline_error_rate == 0.02
    assert tel.genai_input_tokens is None
    assert tel.anomaly_detected is False  # the string "false" used to read as True
    assert tel.anomaly_score is None


def test_throughput_prefers_the_registry_rps_key():
    assert AgentTelAttributes.from_span_attributes(
        {"agenttel.baseline.throughput_rps": 2.0, "agenttel.baseline.throughput_rpm": 999.0},
    ).baseline_throughput_rpm == 120.0
    assert AgentTelAttributes.from_span_attributes(
        {"agenttel.baseline.throughput_rpm": 30.0},
    ).baseline_throughput_rpm == 30.0


def test_the_sdk_topology_dependencies_become_dependency_targets():
    """The Java SDK sends a JSON array of descriptors on the resource."""
    tel = AgentTelAttributes.from_span_attributes({
        "agenttel.topology.dependencies":
            '[{"name":"payment-service","type":"internal_service","criticality":"required"},'
            '{"name":"postgres","type":"database"}]',
    })
    assert tel.dependency_targets == ["payment-service", "postgres"]


def test_topology_dependencies_as_names_and_with_the_legacy_list():
    """attributes.json describes it as comma-separated names; the legacy list still counts, once."""
    assert AgentTelAttributes.from_span_attributes(
        {"agenttel.topology.dependencies": "payment-service, postgres"},
    ).dependency_targets == ["payment-service", "postgres"]
    assert AgentTelAttributes.from_span_attributes({
        "agenttel.dependency.targets": '["postgres"]',
        "agenttel.topology.dependencies": '[{"name":"postgres"},{"name":"redis"},{"type":"no-name"}]',
    }).dependency_targets == ["postgres", "redis"]


_TELEMETRY_LOGGER = "agenttel_server.models.telemetry"

# (the new key, its value), (the old key, its value), the field, what it reads.
_RENAMED = [
    (("agenttel.deployment.version", "2.0"), ("agenttel.deploy.version", "1.0"), "deploy_version", ("2.0", "1.0")),
    (("deployment.environment", "prod"), ("agenttel.deploy.environment", "qa"), "deploy_environment", ("prod", "qa")),
    (("cloud.region", "eu-west-1"), ("agenttel.deploy.region", "us"), "deploy_region", ("eu-west-1", "us")),
    (("agenttel.decision.retryable", True), ("agenttel.error.is_retryable", False), "decision_retryable",
     (True, False)),
    (("agenttel.anomaly.latency_z_score", 3.5), ("agenttel.anomaly.z_score", 1.5), "anomaly_z_score", (3.5, 1.5)),
    (("gen_ai.system", "anthropic"), ("agenttel.genai.system", "openai"), "genai_system", ("anthropic", "openai")),
    (("gen_ai.request.model", "m-new"), ("agenttel.genai.model", "m-old"), "genai_model", ("m-new", "m-old")),
    (("agenttel.baseline.throughput_rps", 2.0), ("agenttel.baseline.throughput_rpm", 30.0),
     "baseline_throughput_rpm", (120.0, 30.0)),
    (("agenttel.slo.target", 0.999), ("agenttel.slo.availability_target", 0.95), "slo_availability_target",
     (0.999, 0.95)),
    (("agenttel.slo.target", 300.0), ("agenttel.slo.latency_target_ms", 500.0), "slo_latency_target_ms",
     (300.0, 500.0)),
    (("agenttel.decision.fallback_available", False), ("agenttel.decision.fallback", "use cache"),
     "decision_fallback_available", (False, True)),
    (("gen_ai.usage.input_tokens", 7), ("agenttel.genai.tokens_total", 40), "genai_tokens_total", (7, 40)),
    (("feature_flag.key", "new-checkout"), ("agenttel.feature.flags", ["old-flag"]), "feature_flags",
     (["new-checkout"], ["old-flag"])),
    (("agenttel.topology.dependencies", "redis"), ("agenttel.dependency.targets", ["postgres"]),
     "dependency_targets", (["redis"], ["postgres"])),
]
_IDS = [old[0] for _, old, _, _ in _RENAMED]


@pytest.mark.parametrize(("new", "old", "field", "expected"), _RENAMED, ids=_IDS)
def test_the_registry_name_works_and_logs_nothing(new, old, field, expected, caplog):
    with caplog.at_level(logging.DEBUG, logger=_TELEMETRY_LOGGER):
        tel = AgentTelAttributes.from_span_attributes({new[0]: new[1]})
    assert getattr(tel, field) == expected[0]
    assert caplog.messages == []


@pytest.mark.parametrize(("new", "old", "field", "expected"), _RENAMED, ids=_IDS)
def test_the_old_name_works_for_a_release_and_logs_at_debug(new, old, field, expected, caplog):
    with caplog.at_level(logging.DEBUG, logger=_TELEMETRY_LOGGER):
        tel = AgentTelAttributes.from_span_attributes({old[0]: old[1]})
    assert getattr(tel, field) == expected[1]
    assert [r.levelno for r in caplog.records] == [logging.DEBUG]
    assert old[0] in caplog.text


_SAME_FIELD_ONLY = [case for case in _RENAMED if case[0][0] != "agenttel.topology.dependencies"]


@pytest.mark.parametrize(
    ("new", "old", "field", "expected"), _SAME_FIELD_ONLY, ids=[c[1][0] for c in _SAME_FIELD_ONLY],
)
def test_the_registry_name_wins_and_the_old_one_isnt_logged(new, old, field, expected, caplog):
    with caplog.at_level(logging.DEBUG, logger=_TELEMETRY_LOGGER):
        tel = AgentTelAttributes.from_span_attributes({new[0]: new[1], old[0]: old[1]})
    assert getattr(tel, field) == expected[0]
    assert caplog.messages == []


def test_both_dependency_lists_still_count_and_the_old_one_is_logged(caplog):
    with caplog.at_level(logging.DEBUG, logger=_TELEMETRY_LOGGER):
        tel = AgentTelAttributes.from_span_attributes({
            "agenttel.dependency.targets": ["postgres"],
            "agenttel.topology.dependencies": "postgres, redis",
        })
    assert tel.dependency_targets == ["postgres", "redis"]
    assert "agenttel.dependency.targets" in caplog.text


def test_declared_dependency_metrics_are_old_names_and_a_bad_one_reads_as_missing(caplog):
    with caplog.at_level(logging.DEBUG, logger=_TELEMETRY_LOGGER):
        tel = AgentTelAttributes.from_span_attributes({
            "agenttel.topology.dependencies": "postgres,redis",
            "agenttel.dependency.postgres.latency_ms": 12.5,
            "agenttel.dependency.postgres.error_rate": "bad",
            "agenttel.dependency.redis.latency_ms": "fast",
        })
    assert tel.dependency_metrics == {"postgres": {"latency_ms": 12.5}}
    assert "agenttel.dependency.*.latency_ms" in caplog.text
    assert "agenttel.dependency.*.error_rate" not in caplog.text


def test_one_slo_target_is_one_kind_and_the_old_key_can_give_the_other():
    assert AgentTelAttributes.from_span_attributes({"agenttel.slo.target": 0.999}).slo_latency_target_ms is None
    assert AgentTelAttributes.from_span_attributes({"agenttel.slo.target": 300}).slo_availability_target is None
    tel = AgentTelAttributes.from_span_attributes(
        {"agenttel.slo.target": 0.999, "agenttel.slo.latency_target_ms": 300},
    )
    assert (tel.slo_availability_target, tel.slo_latency_target_ms) == (0.999, 300.0)


def test_the_old_fallback_key_held_the_fallback_itself_or_a_flag():
    tel = AgentTelAttributes.from_span_attributes({"agenttel.decision.fallback": "use cache"})
    assert (tel.decision_fallback_available, tel.decision_fallback_description) == (True, "use cache")
    tel = AgentTelAttributes.from_span_attributes({"agenttel.decision.fallback": True})
    assert (tel.decision_fallback_available, tel.decision_fallback_description) == (True, None)
    tel = AgentTelAttributes.from_span_attributes({"agenttel.decision.fallback": "false"})
    assert (tel.decision_fallback_available, tel.decision_fallback_description) == (False, None)
    tel = AgentTelAttributes.from_span_attributes({
        "agenttel.decision.fallback_available": True, "agenttel.decision.fallback_description": "stale read",
    })
    assert (tel.decision_fallback_available, tel.decision_fallback_description) == (True, "stale read")


def test_token_counts_add_up_from_what_was_sent():
    tel = AgentTelAttributes.from_span_attributes(
        {"gen_ai.usage.input_tokens": 10, "gen_ai.usage.output_tokens": 5},
    )
    assert (tel.genai_input_tokens, tel.genai_output_tokens, tel.genai_tokens_total) == (10, 5, 15)
    assert AgentTelAttributes.from_span_attributes({"gen_ai.usage.output_tokens": 5}).genai_tokens_total == 5
    assert AgentTelAttributes.from_span_attributes({}).genai_tokens_total is None


def test_otel_user_and_flag_names_are_read():
    tel = AgentTelAttributes.from_span_attributes({
        "user.id": "u-1", "feature_flag.key": "new-checkout", "feature_flag.variant": "on",
    })
    assert (tel.user_id, tel.feature_flags, tel.feature_flag_variant) == ("u-1", ["new-checkout"], "on")


def test_deployment_environment_name_is_the_current_otel_key():
    assert AgentTelAttributes.from_span_attributes({
        "deployment.environment.name": "prod", "deployment.environment": "old", "agenttel.deploy.environment": "older",
    }).deploy_environment == "prod"


@pytest.mark.parametrize("key", [
    "agenttel.capacity.utilization",
    "agenttel.capacity.queue_depth",
    "agenttel.capacity.connections_active",
    "agenttel.user.segment",
    "agenttel.user.tenant",
    "agenttel.deploy.canary",
])
def test_a_key_with_no_definition_is_ignored(key, caplog):
    with caplog.at_level(logging.DEBUG, logger=_TELEMETRY_LOGGER):
        tel = AgentTelAttributes.from_span_attributes({key: 0.5})
    assert tel == AgentTelAttributes()  # no field took it, nor custom
    assert caplog.messages == []


def test_the_attributes_model_keeps_no_field_for_a_dropped_key():
    gone = {
        "capacity_utilization", "capacity_queue_depth", "capacity_connections_active",
        "user_segment", "user_tenant", "deploy_canary",
    }
    assert gone.isdisjoint(AgentTelAttributes.model_fields)


def test_the_registry_defines_the_names_read_for_genai():
    assert {"gen_ai.system", "gen_ai.request.model", "gen_ai.usage.input_tokens"} <= set(ATTRIBUTE_TYPES)


@pytest.mark.parametrize(("sent", "reads"), [
    ("critical", "critical"),
    ("standard", "standard"),
    ("background", "background"),
    ("internal", "background"),
    ("experimental", "background"),
    ("INTERNAL", "background"),
    ("something-else", "standard"),  # a tier the platform has no targets for is standard
    ("platinum", "standard"),
])
def test_tiers_map_to_the_ones_the_platform_has(sent, reads):
    assert service_tier(sent) == reads
    assert AgentTelAttributes.from_span_attributes({"agenttel.topology.tier": sent}).topology_tier == reads


def test_no_tier_stays_no_tier():
    assert AgentTelAttributes.from_span_attributes({}).topology_tier is None


@pytest.mark.parametrize("value", ["inf", "nan", float("inf"), float("nan")])
@pytest.mark.parametrize("key", ["gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens", "agenttel.genai.tokens_total"])
def test_a_token_count_that_isnt_a_number_doesnt_fail_the_span(key, value):
    assert AgentTelAttributes.from_span_attributes({key: value}).genai_tokens_total in (None, 0)


def test_an_empty_new_name_doesnt_hide_the_old_one():
    attrs = AgentTelAttributes.from_span_attributes({"agenttel.deployment.version": "", "agenttel.deploy.version": "1.2.3"})
    assert attrs.deploy_version == "1.2.3"


@pytest.mark.parametrize("saved", ["internal", "experimental", "background"])
def test_a_saved_tier_reads_as_the_platforms(saved):
    assert Service(name="s", tier=saved).tier == "background"
