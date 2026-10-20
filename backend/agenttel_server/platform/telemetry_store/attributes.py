"""How attribute values come back from every store (spec §6.4).

    str, bool ───────────────▶ as sent
    int, float ──────────────▶ int when integral (and exact), else float
    list, dict (array, kvlist) ▶ JSON text
    bytes ───────────────────▶ base64 text
    None ────────────────────▶ dropped

ClickHouse keeps numbers in a Float64 map and arrays as JSON text, so the
other stores apply the same rule on read and all three return the same
values for the same input.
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
