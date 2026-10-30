"""PUT /api/settings/llm: what a form can send by accident is trimmed, and what can't work is refused."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from agenttel_server.auth import dependencies
from agenttel_server.config import settings
from agenttel_server.platform.llm import base as llm_base

_FIELDS = ("llm_provider", "llm_model", "llm_api_key", "llm_base_url", "llm_fallback_provider", "llm_background_agents_enabled")


@pytest.fixture(autouse=True)
def platform_admin_and_kept_settings(monkeypatch, isolated_test_tenant):
    monkeypatch.setattr(dependencies, "PLATFORM_TENANT", isolated_test_tenant)
    for name in _FIELDS:
        monkeypatch.setattr(settings, name, getattr(settings, name))
    monkeypatch.setattr(settings, "llm_api_key", "")
    monkeypatch.setattr(settings, "llm_provider", "anthropic")
    monkeypatch.setattr(settings, "llm_model", "")
    monkeypatch.setattr(settings, "llm_base_url", "")
    monkeypatch.setattr(settings, "llm_fallback_provider", "")
    monkeypatch.setattr(llm_base, "_provider", llm_base._provider)
    monkeypatch.setattr(llm_base, "_provider_generation", llm_base._provider_generation)
    provider = AsyncMock()
    provider.complete = AsyncMock(side_effect=RuntimeError("no provider in this test"))
    monkeypatch.setattr(llm_base, "_create_provider", lambda name: provider)
    monkeypatch.setattr("agenttel_server.platform.llm.settings_store.LLMSettingsStore.save_to_db", AsyncMock(), raising=False)


async def test_the_key_and_model_are_trimmed(client):
    answer = await client.put("/api/settings/llm", json={"api_key": "  a-key-value\n", "model": " gpt-4o "})
    assert answer.status_code == 200, answer.text
    assert settings.llm_api_key == "a-key-value"
    assert settings.llm_model == "gpt-4o"
    assert answer.json()["data"]["model"] == "gpt-4o"


@pytest.mark.parametrize("blank", ["", " ", "  \n\t "], ids=repr)
async def test_a_blank_key_is_unset(client, monkeypatch, blank):
    monkeypatch.setattr(settings, "llm_api_key", "the-saved-key")
    answer = await client.put("/api/settings/llm", json={"api_key": blank})
    assert answer.status_code == 200, answer.text
    assert settings.llm_api_key == ""
    assert answer.json()["data"]["api_key_set"] is False
    assert answer.json()["data"]["status"]["mode"] == "rules"


@pytest.mark.parametrize("field", ["provider", "fallback_provider"])
@pytest.mark.parametrize("value", ["nope", "<script>alert(1)</script>", "OPENAI", "open ai"])
async def test_an_unknown_provider_is_refused_and_nothing_changes(client, field, value):
    answer = await client.put("/api/settings/llm", json={field: value, "model": "changed"})
    assert answer.status_code == 422, answer.text
    assert answer.json()["error"]["code"] == "invalid_llm_setting"
    assert answer.json()["error"]["field"] == field
    assert value not in answer.text
    assert settings.llm_model == ""


async def test_no_provider_is_refused_but_no_fallback_is_fine(client):
    assert (await client.put("/api/settings/llm", json={"provider": ""})).status_code == 422
    answer = await client.put("/api/settings/llm", json={"fallback_provider": ""})
    assert answer.status_code == 200, answer.text


@pytest.mark.parametrize("provider", ["anthropic", "openai", "gemini"])  # what Settings offers
async def test_every_provider_the_form_offers_is_saved(client, provider):
    for field in ("provider", "fallback_provider"):
        answer = await client.put("/api/settings/llm", json={field: provider})
        assert answer.status_code == 200, answer.text
        assert answer.json()["data"][field] == provider


async def test_a_provider_with_spaces_around_it_is_saved_without_them(client):
    answer = await client.put("/api/settings/llm", json={"provider": " openai "})
    assert answer.status_code == 200, answer.text
    assert settings.llm_provider == "openai"


@pytest.mark.parametrize("base_url", [
    "https://exa mple.com/", "https://exa mple.com", "http://a b:11434/v1", "https://\\evil.example.com",
    "https://a.example.com\\b/v1", "https://a.example.com\\.b.example.com/v1",
], ids=repr)
async def test_a_space_or_backslash_in_the_host_is_refused(client, base_url):
    answer = await client.put("/api/settings/llm", json={"base_url": base_url})
    assert answer.status_code == 422, answer.text
    assert answer.json()["error"]["code"] == "invalid_base_url"
    assert settings.llm_base_url == ""


@pytest.mark.parametrize(("sent", "saved"), [
    ("https://h.example.com/v1/with space/", "https://h.example.com/v1/with space"),
    ("https://h.example.com/a\\b", "https://h.example.com/a\\b"),
    ("  https://h.example.com/v1/  ", "https://h.example.com/v1"),
    ("http://host.docker.internal:11434/v1", "http://host.docker.internal:11434/v1"),
    ("http://[::1]:8000/v1", "http://[::1]:8000/v1"),
    ("", ""),
], ids=repr)
async def test_a_space_or_backslash_after_the_host_is_the_providers_business(client, sent, saved):
    answer = await client.put("/api/settings/llm", json={"base_url": sent})
    assert answer.status_code == 200, answer.text
    assert settings.llm_base_url == saved
