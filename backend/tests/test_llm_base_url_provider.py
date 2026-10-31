"""A base URL decides where the API key goes, so it belongs to one provider.

    LLM_BASE_URL or the saved base_url ─────▶ the openai provider's, never anthropic's
    LLM_ANTHROPIC_BASE_URL or its column ───▶ the anthropic provider's
    a PUT that changes provider, no base_url ▶ neither is kept: a new key can't follow an old URL

The server that would have received the key is real, on loopback.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from agenttel_server.auth import dependencies
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.platform.llm import base as llm_base
from agenttel_server.platform.llm.anthropic import AnthropicProvider
from agenttel_server.platform.llm.base_url import clean_base_url, client_url
from agenttel_server.platform.llm.openai import OpenAIProvider
from agenttel_server.platform.llm.settings_store import LLMSettingsStore
from tests.test_llm_provider_url import key_and_model, provider_server  # noqa: F401 - fixtures

_FIELDS = ("llm_provider", "llm_model", "llm_api_key", "llm_base_url", "llm_anthropic_base_url", "llm_fallback_provider", "llm_background_agents_enabled")
LEFT_OVER = "http://127.0.0.1:9/v1"


@pytest.fixture(autouse=True)
def _llm_settings_put_back(monkeypatch, isolated_test_tenant):
    monkeypatch.setattr(dependencies, "PLATFORM_TENANT", isolated_test_tenant)
    for name in _FIELDS:
        monkeypatch.setattr(settings, name, getattr(settings, name))
    monkeypatch.setattr(settings, "llm_fallback_provider", "")
    monkeypatch.setattr(settings, "llm_reasoning_effort", "")
    monkeypatch.setattr(llm_base, "_provider", llm_base._provider)
    monkeypatch.setattr(llm_base, "_provider_generation", llm_base._provider_generation)


@pytest.fixture
def no_call(monkeypatch):
    """The connection test a save runs doesn't reach out: where the client points is what is checked."""
    monkeypatch.setattr(AnthropicProvider, "complete", AsyncMock())
    monkeypatch.setattr(OpenAIProvider, "complete", AsyncMock())


async def test_switching_provider_and_typing_a_key_sends_it_nowhere_old(client, provider_server, monkeypatch):  # noqa: F811
    """The attack's blocker: the form sends provider and key, and no base_url."""
    monkeypatch.setattr(settings, "llm_provider", "openai")
    monkeypatch.setattr(settings, "llm_api_key", "ollama")
    monkeypatch.setattr(settings, "llm_model", "llama3")
    monkeypatch.setattr(settings, "llm_base_url", f"{provider_server.origin}/v1")
    monkeypatch.setattr(AnthropicProvider, "complete", AsyncMock())

    answer = await client.put("/api/settings/llm", json={"provider": "anthropic", "model": "", "api_key": "sk-ant-REALKEY"})

    assert answer.status_code == 200, answer.text
    assert answer.json()["data"]["base_url_set"] is False
    assert settings.llm_base_url == ""
    assert provider_server.arrived == []
    assert str(AnthropicProvider()._client.base_url).startswith("https://api.anthropic.com")


async def test_switching_provider_and_naming_a_base_url_uses_that_one(client, no_call, monkeypatch):
    monkeypatch.setattr(settings, "llm_provider", "openai")
    monkeypatch.setattr(settings, "llm_base_url", LEFT_OVER)
    monkeypatch.setattr(settings, "llm_api_key", "a-key")

    answer = await client.put("/api/settings/llm", json={"provider": "anthropic", "base_url": "https://gateway.example.com/anthropic"})

    assert answer.status_code == 200, answer.text
    assert answer.json()["data"]["base_url"] == "https://gateway.example.com/anthropic"
    assert settings.llm_anthropic_base_url == "https://gateway.example.com/anthropic"
    assert settings.llm_base_url == ""


async def test_switching_back_doesnt_bring_the_old_url_back(client, no_call, monkeypatch):
    monkeypatch.setattr(settings, "llm_provider", "anthropic")
    monkeypatch.setattr(settings, "llm_anthropic_base_url", "https://gateway.example.com/anthropic")
    monkeypatch.setattr(settings, "llm_api_key", "a-key")

    answer = await client.put("/api/settings/llm", json={"provider": "openai", "api_key": "sk-new"})

    assert answer.json()["data"]["base_url_set"] is False
    assert settings.llm_anthropic_base_url == "" and settings.llm_base_url == ""


async def test_a_put_that_keeps_the_provider_keeps_the_base_url(client, no_call, monkeypatch):
    monkeypatch.setattr(settings, "llm_provider", "openai")
    monkeypatch.setattr(settings, "llm_base_url", LEFT_OVER)
    monkeypatch.setattr(settings, "llm_api_key", "a-key")

    answer = await client.put("/api/settings/llm", json={"provider": "openai", "model": "llama3"})

    assert answer.json()["data"]["base_url_set"] is True
    assert settings.llm_base_url == LEFT_OVER


async def test_the_anthropic_provider_doesnt_use_the_openai_url_after_an_upgrade(key_and_model, monkeypatch):  # noqa: F811
    """An install already on anthropic, with LLM_BASE_URL left set: nobody does anything, and the key stays home."""
    monkeypatch.setattr(settings, "llm_provider", "anthropic")
    monkeypatch.setattr(settings, "llm_base_url", LEFT_OVER)

    assert str(AnthropicProvider()._client.base_url).startswith("https://api.anthropic.com")


async def test_the_answer_for_anthropic_is_about_anthropics_url(client, monkeypatch):
    monkeypatch.setattr(settings, "llm_provider", "anthropic")
    monkeypatch.setattr(settings, "llm_base_url", LEFT_OVER)
    monkeypatch.setattr(settings, "llm_anthropic_base_url", "")

    data = (await client.get("/api/settings/llm")).json()["data"]

    assert (data["base_url"], data["base_url_set"]) == ("", False)


async def test_a_put_on_anthropic_saves_anthropics_url_and_clears_only_that(client, no_call, monkeypatch):
    monkeypatch.setattr(settings, "llm_provider", "anthropic")
    monkeypatch.setattr(settings, "llm_api_key", "a-key")
    monkeypatch.setattr(settings, "llm_base_url", LEFT_OVER)

    await client.put("/api/settings/llm", json={"base_url": "https://gateway.example.com/a"})
    assert settings.llm_anthropic_base_url == "https://gateway.example.com/a"
    assert settings.llm_base_url == LEFT_OVER

    await client.put("/api/settings/llm", json={"base_url": ""})
    assert settings.llm_anthropic_base_url == ""


async def _row_with(provider: str, base_url: str, anthropic_base_url: str) -> None:
    await storage.db.execute(
        "UPDATE llm_settings SET provider = $1, model = '', api_key_encrypted = $2, fallback_provider = '', "
        "base_url = $3, anthropic_base_url = $4 WHERE id = 1",
        (provider, LLMSettingsStore._encrypt("a-key"), base_url, anthropic_base_url),
    )
    await storage.db.commit()


@pytest.fixture(autouse=True)
async def row_put_back():
    result = await storage.db.execute("SELECT provider, model, api_key_encrypted, fallback_provider, base_url, anthropic_base_url FROM llm_settings WHERE id = 1")
    before = tuple(await result.fetchone())
    yield
    await storage.db.execute(
        "UPDATE llm_settings SET provider = $1, model = $2, api_key_encrypted = $3, fallback_provider = $4, base_url = $5, anthropic_base_url = $6 WHERE id = 1",
        before,
    )
    await storage.db.commit()


async def test_a_stored_row_on_anthropic_doesnt_apply_its_openai_url():
    await _row_with("anthropic", LEFT_OVER, "")

    assert await LLMSettingsStore().load_from_db(storage.db) is True

    assert settings.llm_base_url == LEFT_OVER
    assert settings.llm_anthropic_base_url == ""
    assert str(AnthropicProvider()._client.base_url).startswith("https://api.anthropic.com")


async def test_a_stored_anthropic_url_survives_a_restart():
    settings.llm_provider, settings.llm_api_key = "anthropic", "a-key"
    settings.llm_model, settings.llm_base_url, settings.llm_anthropic_base_url = "", "", "https://gateway.example.com/a"

    await LLMSettingsStore().save_to_db()
    settings.llm_anthropic_base_url = ""
    assert await LLMSettingsStore().load_from_db(storage.db) is True

    assert settings.llm_anthropic_base_url == "https://gateway.example.com/a"


# --- what a provider's server receives ------------------------------------------------------


@pytest.mark.parametrize("path", ["/gw/v1", "/gw/v1/", "/gw"], ids=repr)
async def test_anthropics_v1_isnt_sent_twice(provider_server, key_and_model, monkeypatch, path):  # noqa: F811
    """The SDK adds /v1 itself, and the /v1 form is what a URL copied from an OpenAI gateway has."""
    monkeypatch.setattr(settings, "llm_anthropic_base_url", f"{provider_server.origin}{path}?api-version=x")

    await AnthropicProvider().complete("s", "u")

    target, _, query = provider_server.arrived[0].partition("?")
    assert target == "/gw/v1/messages"
    assert "api-version=x" in query


async def test_openai_keeps_its_v1(provider_server, key_and_model, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "llm_base_url", f"{provider_server.origin}/gw/v1?api-version=x")

    await OpenAIProvider().complete("s", "u")

    assert provider_server.arrived[0].partition("?")[0] == "/gw/v1/chat/completions"


@pytest.mark.parametrize(("sent", "saved", "query"), [
    ("https://example.com/v1?key=abc/", "https://example.com/v1?key=abc/", {"key": "abc/"}),
    ("https://example.com/v1?sig=abc%2F&key=abc//", "https://example.com/v1?sig=abc%2F&key=abc//", {"sig": "abc/", "key": "abc//"}),
    ("https://example.com/v1?redirect=http://x/", "https://example.com/v1?redirect=http://x/", {"redirect": "http://x/"}),
    ("https://example.com/v1/?key=abc", "https://example.com/v1?key=abc", {"key": "abc"}),
    ("https://example.com/v1//", "https://example.com/v1", None),
], ids=repr)
def test_only_the_paths_slash_is_trimmed(sent, saved, query):
    assert clean_base_url(sent) == saved
    assert client_url(saved)[1] == query
