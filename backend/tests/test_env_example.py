"""backend/.env.example names every LLM provider the backend accepts, and says which .env it is for."""

import re
from pathlib import Path

from agenttel_server.platform.llm.base import KNOWN_PROVIDERS

EXAMPLE = Path(__file__).resolve().parents[1] / ".env.example"


def test_lists_every_known_llm_provider():
    line = re.search(r"^# LLM Provider: (.+)$", EXAMPLE.read_text(), re.MULTILINE)
    assert line, "the LLM Provider comment is missing"
    assert {name.strip() for name in line.group(1).split("|")} == set(KNOWN_PROVIDERS)


def test_says_it_is_not_the_compose_env_file():
    # It turns sign-in off (AUTH_ENABLED=false), so it must not read as the .env docker compose takes.
    text = EXAMPLE.read_text()
    assert "AUTH_ENABLED=false" in text
    head = text.split("\n\n", 1)[0]
    assert "copy to backend/.env" in head
    assert "Not for the .env next to docker-compose.yml" in head
