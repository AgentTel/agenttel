"""PagerDuty's Events API v2 request rules, and what a body breaks of them.

    tests/fixtures/pagerduty_events_v2.json ── the rules as a schema per event action, with the pages they were read
                                               from and the day
    broken_rules(body) ───────────────────── each rule the body breaks, by its path; [] when it fits

The schema is JSON Schema's own words, for the few this needs. It is stricter than PagerDuty in one way: a field its
docs don't name is a broken rule, so a misspelt one is caught.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

RULES = json.loads((Path(__file__).parent / "fixtures" / "pagerduty_events_v2.json").read_text(encoding="utf-8"))
_TYPES = {"object": dict, "array": list, "string": str}
_KNOWN_WORDS = frozenset({"type", "required", "properties", "items", "enum", "minLength", "maxLength", "format"})


def broken_rules(body: object) -> list[str]:
    """What in ``body`` breaks the request rules for its event action, as plain words; [] when none does."""
    if not isinstance(body, dict):
        return ["the body isn't a JSON object"]
    schema = RULES["actions"].get(body.get("event_action"))
    if schema is None:
        return [f"event_action must be one of {', '.join(RULES['actions'])}"]
    broken = _broken(body, schema, "")
    if len(json.dumps(body).encode()) > RULES["max_bytes"]:
        broken.append(f"the body is over {RULES['max_bytes']} bytes")
    return broken


def _broken(value: object, schema: dict, at: str) -> list[str]:
    name = at or "the body"
    unread = schema.keys() - _KNOWN_WORDS
    assert not unread, f"the schema for {name} uses {sorted(unread)}, which this doesn't check"
    if not isinstance(value, _TYPES[schema["type"]]):
        return [f"{name} must be a JSON {schema['type']}"]
    if isinstance(value, dict):
        fields = schema.get("properties")
        broken = [f"{_under(at, key)} is required" for key in schema.get("required", ()) if key not in value]
        if fields is not None:
            broken += [f"{_under(at, key)} isn't a field PagerDuty names" for key in value if key not in fields]
            broken += [rule for key in value if key in fields for rule in _broken(value[key], fields[key], _under(at, key))]
        return broken
    if isinstance(value, list):
        return [rule for i, item in enumerate(value) for rule in _broken(item, schema["items"], f"{at}[{i}]")]
    broken = []
    if "enum" in schema and value not in schema["enum"]:
        broken.append(f"{name} must be one of {', '.join(schema['enum'])}")
    if len(value) < schema.get("minLength", 0):
        broken.append(f"{name} must have {schema['minLength']} characters or more")
    if len(value) > schema.get("maxLength", len(value)):
        broken.append(f"{name} must have {schema['maxLength']} characters or fewer")
    if schema.get("format") == "date-time" and not _is_time(value):
        broken.append(f"{name} must be an ISO 8601 time with its zone")
    return broken


def _under(at: str, key: str) -> str:
    return f"{at}.{key}" if at else key


def _is_time(value: str) -> bool:
    try:
        return datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return False
