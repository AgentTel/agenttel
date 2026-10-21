"""How attribute values come back from every store (spec §6.4).

    str, bool ───────────────▶ as sent
    int, float ──────────────▶ int when integral (and exact), else float
    list, dict (array, kvlist) ▶ JSON text
    bytes ───────────────────▶ base64 text
    None ────────────────────▶ dropped

ClickHouse keeps numbers in a Float64 map and arrays as JSON text, so the
other stores apply the same rule on read and all three return the same
values for the same input. ``split_typed`` and ``join_typed`` convert to and
from ClickHouse's typed maps.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping
from typing import Any

from agenttel_server.models.telemetry_store import AttributeValue

_EXACT_INT_LIMIT = 2**53


def read_back(value: Any) -> AttributeValue | None:
    """One attribute value as stores return it, or None when it should be dropped."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        number = float(value)
        if number.is_integer() and abs(number) < _EXACT_INT_LIMIT:
            return int(number)
        return number
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray)):
        return base64.b64encode(bytes(value)).decode("ascii")
    return json.dumps(value, separators=(",", ":"), sort_keys=True, default=str)


def read_back_all(attributes: Mapping[str, Any]) -> dict[str, AttributeValue]:
    """A whole attribute map as stores return it."""
    result: dict[str, AttributeValue] = {}
    for key, value in attributes.items():
        converted = read_back(value)
        if converted is not None:
            result[key] = converted
    return result


TypedMaps = tuple[dict[str, str], dict[str, float], dict[str, bool]]


def split_typed(attributes: Mapping[str, Any]) -> TypedMaps:
    """Attributes as the typed maps ClickHouse stores (spec §6.4): strings, numbers, bools.

    Values go through ``read_back`` first, so arrays and kvlists land in the
    string map as JSON text and bytes as base64, exactly as every store returns them.
    """
    strings: dict[str, str] = {}
    numbers: dict[str, float] = {}
    bools: dict[str, bool] = {}
    for key, value in attributes.items():
        converted = read_back(value)
        if converted is None:
            continue
        if isinstance(converted, bool):
            bools[key] = converted
        elif isinstance(converted, (int, float)):
            numbers[key] = float(converted)
        else:
            strings[key] = converted
    return strings, numbers, bools


def join_typed(
    strings: Mapping[str, str], numbers: Mapping[str, float], bools: Mapping[str, bool],
) -> dict[str, AttributeValue]:
    """The typed maps back as one attribute map, numbers by the read-back rule."""
    result: dict[str, AttributeValue] = dict(strings)
    for key, value in numbers.items():
        result[key] = read_back(value)  # type: ignore[assignment]
    for key, value in bools.items():
        result[key] = bool(value)
    return result
