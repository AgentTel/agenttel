"""backend/.env.example names every LLM provider the backend accepts, says which .env it is for, and
keeps the code's safe defaults for every security setting it sets."""

import re
from pathlib import Path

import pytest

from agenttel_server.config import Settings
from agenttel_server.platform.llm.base import KNOWN_PROVIDERS

EXAMPLE = Path(__file__).resolve().parents[1] / ".env.example"

# Settings whose example value decides whether a copied file is safe. Each one the file sets must
# hold what config.py would use with the line left out.
SECURITY_SETTINGS = (
    "AUTH_ENABLED",
    "DEMO_ENDPOINTS_ENABLED",
    "SIGNUP_ENABLED",
    "READ_ONLY_DEMO",
    "MCP_ENABLED",
    "JWT_SECRET_KEY",
    "DEFAULT_ADMIN_PASSWORD",
    "AGENT_DEFAULT_POLICY",
    "TRUSTED_PROXIES",
)


def _set_lines() -> dict[str, str]:
    """The settings the file sets: KEY=value lines that aren't comments."""
    values = {}
    for line in EXAMPLE.read_text().splitlines():
        match = re.match(r"^([A-Z][A-Z0-9_]*)=(.*)$", line)
        if match:
            values[match.group(1)] = match.group(2).strip()
    return values


def _as_setting(name: str, raw: str):
    """The value Settings reads from this text, without the rest of the environment."""
    field = Settings.model_fields[name.lower()]
    if field.annotation is bool:
        return raw.lower() in ("1", "true", "yes", "on")
    return raw


def test_lists_every_known_llm_provider():
    line = re.search(r"^# LLM Provider: (.+)$", EXAMPLE.read_text(), re.MULTILINE)
    assert line, "the LLM Provider comment is missing"
    assert {name.strip() for name in line.group(1).split("|")} == set(KNOWN_PROVIDERS)


def test_says_it_is_not_the_compose_env_file():
    head = EXAMPLE.read_text().split("\n\n", 1)[0]
    assert "copy to backend/.env" in head
    assert "Not for the .env next to docker-compose.yml" in head


@pytest.mark.parametrize("name", SECURITY_SETTINGS)
def test_security_settings_match_the_code_defaults(name):
    values = _set_lines()
    if name not in values:
        return
    default = Settings.model_fields[name.lower()].default
    assert _as_setting(name, values[name]) == default, (
        f"backend/.env.example sets {name}={values[name]}, but config.py defaults it to {default!r}: "
        "a copied file must keep the safe default"
    )


def test_sets_sign_in_and_demo_endpoints_explicitly():
    # The two a contributor is most likely to want to change, so the file shows them, safe.
    values = _set_lines()
    assert values.get("AUTH_ENABLED") == "true"
    assert values.get("DEMO_ENDPOINTS_ENABLED") == "false"


def test_says_how_to_turn_demo_endpoints_on():
    text = EXAMPLE.read_text()
    before = text.split("\nDEMO_ENDPOINTS_ENABLED=", 1)[0].rsplit("\n\n", 1)[-1]
    assert "DEMO_ENDPOINTS_ENABLED=true" in before, "the comment above it says how to turn it on"
