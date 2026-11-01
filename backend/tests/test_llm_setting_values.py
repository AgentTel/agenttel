"""PUT /api/settings/llm: what a form can send by accident is trimmed, and what can't work is refused."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from agenttel_server.auth import dependencies
from agenttel_server.config import settings
from agenttel_server.platform.llm import base as llm_base

_FIELDS = ("llm_provider", "llm_model", "llm_api_key", "llm_base_url", "llm_anthropic_base_url", "llm_fallback_provider", "llm_background_agents_enabled")


@pytest.fixture(autouse=True)
def platform_admin_and_kept_settings(monkeypatch, isolated_test_tenant):
    monkeypatch.setattr(dependencies, "PLATFORM_TENANT", isolated_test_tenant)
    for name in _FIELDS:
        monkeypatch.setattr(settings, name, getattr(settings, name))
    monkeypatch.setattr(settings, "llm_api_key", "")
    monkeypatch.setattr(settings, "llm_provider", "openai")  # the provider LLM_BASE_URL is for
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


# --- what a form can send -------------------------------------------------------------


@pytest.mark.parametrize(("sent", "saved"), [
    ("HTTPS://api.example.com/v1", "https://api.example.com/v1"), ("HtTp://api.example.com/v1", "http://api.example.com/v1"),
    ("  HTTP://API.example.com/V1 ", "http://API.example.com/V1"),
], ids=repr)
async def test_a_schemes_case_doesnt_matter(client, sent, saved):
    answer = await client.put("/api/settings/llm", json={"base_url": sent})
    assert answer.status_code == 200, answer.text
    assert settings.llm_base_url == saved


@pytest.mark.parametrize("port", ["99999", "65536", "0"])
async def test_a_port_out_of_range_is_refused(client, port):
    answer = await client.put("/api/settings/llm", json={"base_url": f"http://x.example.com:{port}/v1"})
    assert answer.status_code == 422, answer.text
    assert answer.json()["error"]["code"] == "invalid_base_url"
    assert settings.llm_base_url == ""


@pytest.mark.parametrize("port", ["1", "443", "65535"])
async def test_a_port_in_range_is_saved(client, port):
    answer = await client.put("/api/settings/llm", json={"base_url": f"http://x.example.com:{port}/v1"})
    assert answer.status_code == 200, answer.text


@pytest.mark.parametrize(("sent", "saved"), [("gpt-4o\n", "gpt-4o"), ("\tgpt-4o ", "gpt-4o"), ("ft:gpt-4o:org::abc", "ft:gpt-4o:org::abc"), ("org/model:tag", "org/model:tag")], ids=repr)
async def test_a_model_is_trimmed_before_it_is_checked(client, sent, saved):
    answer = await client.put("/api/settings/llm", json={"model": sent})
    assert answer.status_code == 200, answer.text
    assert settings.llm_model == saved


@pytest.mark.parametrize(("field", "value"), [("model", "gpt\n4o"), ("provider", "open\nai"), ("fallback_provider", "open\tai")], ids=repr)
async def test_a_control_character_inside_a_value_is_still_refused(client, field, value):
    answer = await client.put("/api/settings/llm", json={field: value})
    assert answer.status_code == 422, answer.text
    assert answer.json()["error"]["code"] == "invalid_llm_setting"


@pytest.mark.parametrize("key", [
    "sk-ant-…abcd", "sk-ant-abc\r\nX-Evil: 1", "a\u0000b", "a\tb", "abcdefgh...wxyz", "sk-abcde*****wxyz", "…", "kéy", "x" * 100_000, "x" * 4097,
], ids=lambda one: repr(one)[:24])
async def test_a_key_that_cant_be_one_is_refused_and_the_saved_key_stays(client, monkeypatch, key):
    monkeypatch.setattr(settings, "llm_api_key", "the-saved-key")
    answer = await client.put("/api/settings/llm", json={"api_key": key})
    assert answer.status_code == 422, answer.text
    assert answer.json()["error"]["code"] == "invalid_llm_setting"
    assert answer.json()["error"]["field"] == "api_key"
    assert settings.llm_api_key == "the-saved-key"
    assert key[:20] not in answer.text


@pytest.mark.parametrize("key", ["sk-ant-api03-abc_DEF-123", "ollama", "x" * 4096, "key.with.single.dots", "a*b"], ids=lambda one: one[:24])
async def test_a_key_that_can_be_one_is_saved(client, key):
    answer = await client.put("/api/settings/llm", json={"api_key": key})
    assert answer.status_code == 200, answer.text
    assert settings.llm_api_key == key
