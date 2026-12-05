"""Running without an LLM key is a supported mode, so it isn't logged as a warning.

    no key, the process that runs the agents ──▶ one INFO line at start
    no key, ingest or API-only processes ─────▶ nothing (they run no agents)
    no key, each chat message ────────────────▶ DEBUG, as the agents log their fallback
    a key the provider rejects, a chat message ▶ WARNING with the error's type and status, never its text
"""

from __future__ import annotations

import logging

import pytest
from httpx import AsyncClient

from agenttel_server import main
from agenttel_server.api import chat as chat_api
from agenttel_server.config import Settings, settings
from agenttel_server.platform.roles import parse_roles, startup_plan

NO_KEY = "No LLM key"


def _plan(role: str):
    return startup_plan(parse_roles(role), redis_available=True)


@pytest.mark.parametrize(("role", "lines"), [("all", 1), ("api,worker", 1), ("worker", 1), ("ingest", 0), ("api", 0)])
def test_no_key_is_said_once_at_info_where_the_agents_run(role, lines, monkeypatch, caplog):
    monkeypatch.setattr(settings, "llm_api_key", "")
    with caplog.at_level(logging.DEBUG, logger="agenttel_server.main"):
        main.log_llm_mode(_plan(role))
    said = [r for r in caplog.records if r.name == "agenttel_server.main" and NO_KEY in r.getMessage()]
    assert [r.levelno for r in said] == [logging.INFO] * lines
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_a_production_config_without_a_key_logs_no_warning(caplog):
    """Settings are read by every process, ingest included: not the place to say it."""
    with caplog.at_level(logging.DEBUG, logger="agenttel_server.config"):
        Settings(
            environment="production",
            auth_enabled=True,
            storage_backend="postgres",
            redis_url="redis://localhost",
            frontend_url="https://app.example.com",
            default_admin_password="secure-password",
            demo_endpoints_enabled=False,
            jwt_secret_key="a-real-secret-key-that-is-secure",
            llm_api_key="",
        )
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_a_key_is_said_at_info_where_the_agents_run(monkeypatch, caplog):
    monkeypatch.setattr(settings, "llm_api_key", "a-key-for-the-test")
    with caplog.at_level(logging.DEBUG, logger="agenttel_server.main"):
        main.log_llm_mode(_plan("api,worker"))
    assert [(r.levelno, r.getMessage()) for r in caplog.records if r.name == "agenttel_server.main"] == [
        (logging.INFO, f"LLM provider '{settings.llm_provider}' configured (mode: llm)"),
    ]
    assert "a-key-for-the-test" not in caplog.text


async def test_a_chat_message_without_a_key_logs_no_warning(client: AsyncClient, monkeypatch, caplog):
    monkeypatch.setattr(settings, "llm_api_key", "")
    with caplog.at_level(logging.DEBUG, logger="agenttel_server.api.chat"):
        answer = await client.post("/api/chat", json={"message": "Any pending approvals?"})
    assert answer.status_code == 200
    chat_lines = [r for r in caplog.records if r.name == "agenttel_server.api.chat"]
    assert chat_lines and all(r.levelno < logging.WARNING for r in chat_lines)


class _RejectedKeyError(Exception):
    """What a provider's SDK raises for a key it doesn't accept."""

    status_code = 401


class _RejectingProvider:
    async def complete(self, **_: object) -> object:
        raise _RejectedKeyError("invalid x-api-key: sk-ant-the-rejected-key")


async def test_a_chat_message_with_a_rejected_key_still_warns(client: AsyncClient, monkeypatch, caplog):
    monkeypatch.setattr(settings, "llm_api_key", "sk-ant-the-rejected-key")
    monkeypatch.setattr(chat_api, "get_provider", lambda: _RejectingProvider())
    with caplog.at_level(logging.DEBUG, logger="agenttel_server.api.chat"):
        answer = await client.post("/api/chat", json={"message": "Any pending approvals?"})
    assert answer.status_code == 200
    warnings = [r for r in caplog.records if r.name == "agenttel_server.api.chat" and r.levelno >= logging.WARNING]
    assert [r.getMessage() for r in warnings] == ["LLM unavailable for chat, using fallback: _RejectedKeyError (401)"]
    assert "sk-ant-the-rejected-key" not in caplog.text
