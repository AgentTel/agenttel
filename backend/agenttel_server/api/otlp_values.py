"""OTLP AnyValue as plain values, one conversion for span and log ingest.

    stringValue, boolValue, intValue, doubleValue ─▶ as sent (0, false and "" kept)
    bytesValue ────────────────────────────────────▶ base64 text, as OTLP/JSON sends it
    arrayValue, kvlistValue ───────────────────────▶ list, dict (their values the same way;
                                                     an empty value inside one is None)
    nothing set ───────────────────────────────────▶ None

Attributes keep these values, so the stores return lists and dicts as JSON text
(``platform/telemetry_store/attributes.py``). A resource keeps text only:
``resource_text``.
"""

from __future__ import annotations

import json

from agenttel_server.models.otlp import OtlpAnyValue, OtlpKeyValue


def any_value(v: OtlpAnyValue) -> object:
    """An OTLP AnyValue as a plain value. Falsy values (0, false, "") are kept."""
    if v.string_value is not None:
        return v.string_value
    if v.bool_value is not None:
        return v.bool_value
    if v.int_value is not None:
        return v.int_value
    if v.double_value is not None:
        return v.double_value
    if v.bytes_value is not None:
        return v.bytes_value  # already base64 text in OTLP/JSON
    if v.array_value is not None:
        return [any_value(item) for item in v.array_value.values]
    if v.kvlist_value is not None:
        return {kv.key: any_value(kv.value) for kv in v.kvlist_value.values}
    return None


def flat_attributes(attributes: list[OtlpKeyValue]) -> dict[str, object]:
    """An OTLP key-value list as a flat dict of plain values (None where nothing was set)."""
    return {kv.key: any_value(kv.value) for kv in attributes}


def resource_text(value: object) -> str:
    """A resource value as text: arrays and maps as JSON, as the stores keep them. str()
    gave Python's repr (['a', 'b']), which nothing could parse back."""
    if isinstance(value, (list, dict)):
        return json.dumps(value, default=str)
    return str(value)


def resource_as_text(attributes: list[OtlpKeyValue]) -> dict[str, str]:
    """A resource's attributes as text, without service.name and values with nothing set."""
    return {
        kv.key: resource_text(value)
        for kv in attributes
        if (value := any_value(kv.value)) is not None and kv.key != "service.name"
    }

