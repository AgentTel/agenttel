"""One OTLP AnyValue conversion for span and log ingest (api/otlp_values.py)."""

from __future__ import annotations

import pytest

from agenttel_server.api.otlp_values import (
    any_value,
    flat_attributes,
    resource_as_text,
    scalar_attributes,
)
from agenttel_server.models.otlp import OtlpAnyValue, OtlpKeyValue


def _value(raw: dict) -> OtlpAnyValue:
    return OtlpAnyValue.model_validate(raw)


def _kvs(raw: dict[str, dict]) -> list[OtlpKeyValue]:
    return [OtlpKeyValue.model_validate({"key": k, "value": v}) for k, v in raw.items()]


@pytest.mark.parametrize(("raw", "expected"), [
    ({"stringValue": "x"}, "x"),
    ({"stringValue": ""}, ""),
    ({"boolValue": False}, False),
    ({"intValue": "0"}, 0),  # OTLP/JSON sends int64 as a string
    ({"doubleValue": 1.5}, 1.5),
    ({"bytesValue": "aGk="}, "aGk="),
    ({"arrayValue": {"values": [{"intValue": 1}, {"stringValue": "a"}, {}]}}, [1, "a", None]),
    ({"arrayValue": {}}, []),
    ({"kvlistValue": {"values": [
        {"key": "m", "value": {"kvlistValue": {"values": [{"key": "on", "value": {"boolValue": True}}]}}},
        {"key": "none", "value": {}},
    ]}}, {"m": {"on": True}, "none": None}),
    ({"kvlistValue": {}}, {}),
    ({}, None),
])
def test_any_value_keeps_every_type(raw, expected):
    assert any_value(_value(raw)) == expected


def test_flat_attributes_keep_structured_values_and_unset_ones_as_none():
    assert flat_attributes(_kvs({
        "tags": {"arrayValue": {"values": [{"stringValue": "a"}]}},
        "zero": {"intValue": 0},
        "unset": {},
    })) == {"tags": ["a"], "zero": 0, "unset": None}


def test_a_resource_is_text_with_structures_as_json_and_without_service_name():
    assert resource_as_text(_kvs({
        "service.name": {"stringValue": "svc"},
        "host.ips": {"arrayValue": {"values": [{"stringValue": "10.0.0.1"}, {"stringValue": "10.0.0.2"}]}},
        "k8s.pod.labels": {"kvlistValue": {"values": [{"key": "app", "value": {"stringValue": "web"}}]}},
        "enabled": {"boolValue": True},
        "replicas": {"intValue": "3"},
        "unset": {},
    })) == {
        "host.ips": '["10.0.0.1", "10.0.0.2"]',
        "k8s.pod.labels": '{"app": "web"}',
        "enabled": "True",
        "replicas": "3",
    }


def test_scalar_attributes_keep_only_strings_bools_and_numbers():
    assert scalar_attributes(_kvs({
        "s": {"stringValue": ""},
        "off": {"boolValue": False},
        "zero": {"intValue": "0"},
        "d": {"doubleValue": 1.5},
        "raw": {"bytesValue": "OS45"},
        "tags": {"arrayValue": {"values": [{"stringValue": "a"}]}},
        "labels": {"kvlistValue": {"values": [{"key": "app", "value": {"stringValue": "web"}}]}},
        "unset": {},
    })) == {"s": "", "off": False, "zero": 0, "d": 1.5}
