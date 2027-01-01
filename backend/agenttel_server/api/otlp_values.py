"""OTLP AnyValue as plain values, one conversion for span and log ingest.

    stringValue, boolValue, intValue, doubleValue ─▶ as sent (0, false and "" kept)
    bytesValue ────────────────────────────────────▶ base64 text, as OTLP/JSON sends it
    arrayValue, kvlistValue ───────────────────────▶ list, dict (their values the same way;
                                                     an empty value inside one is None)
    nothing set ───────────────────────────────────▶ None

Attributes keep these values, so the stores return lists and dicts as JSON text
(``platform/telemetry_store/attributes.py``). A resource keeps text only:
``resource_text``. A log body is text: ``log_body_text``.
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


def scalar_attributes(attributes: list[OtlpKeyValue]) -> dict[str, object]:
    """Only the values sent as a string, bool, int or double: an array, kvlist or bytes
    value, or one with nothing set, is left out (where a single name or number is wanted)."""
    return {kv.key: any_value(kv.value) for kv in attributes if _scalar(kv.value)}


def _scalar(v: OtlpAnyValue) -> bool:
    """Whether any_value takes ``v`` from a string, bool, int or double (not bytes, an array or a kvlist)."""
    return any(x is not None for x in (v.string_value, v.bool_value, v.int_value, v.double_value))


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


def log_body_text(body: OtlpAnyValue | None) -> str:
    """A log body as text a reader can parse back.

    A string or bytes body as sent (bytes as base64 text); an array or kvlist as
    compact JSON text with sorted keys, as the stores write attribute values, but
    with non-ASCII characters as sent rather than \\u escapes, so a text search
    finds them as it does in a string body; a number or bool as its JSON text.
    No body, or one with nothing set, is "".
    """
    return body_value_text(any_value(body) if body is not None else None)


def body_value_text(value: object) -> str:
    """A log body's plain value (``any_value``'s) as ``log_body_text`` writes it."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (list, dict)):
        return json.dumps(value, separators=(",", ":"), sort_keys=True, ensure_ascii=False, default=str)
    return json.dumps(value)
