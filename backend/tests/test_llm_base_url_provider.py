"""A base URL decides where the API key goes, so it belongs to one provider.

    LLM_BASE_URL or the saved base_url ─────▶ the openai provider's, never anthropic's
    LLM_ANTHROPIC_BASE_URL or its column ───▶ the anthropic provider's
    a PUT that changes provider, no base_url ▶ neither is kept: a new key can't follow an old URL
    the same with a URL in use and no new key ▶ a 422: the old key can't follow either
    a saved row ────────────────────────────▶ only the saved provider's URL is applied; a save drops the other

The server that would have received the key is real, on loopback.
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock

import pytest

from agenttel_server.auth import dependencies
from agenttel_server.config import ENVIRONMENT_BASE_URLS, settings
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
    monkeypatch.setitem(ENVIRONMENT_BASE_URLS, "llm_base_url", "")
    monkeypatch.setitem(ENVIRONMENT_BASE_URLS, "llm_anthropic_base_url", "")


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


GATEWAY = "https://gateway.example.com/anthropic"


@pytest.fixture
def on_a_gateway(monkeypatch):
    monkeypatch.setattr(settings, "llm_provider", "anthropic")
    monkeypatch.setattr(settings, "llm_anthropic_base_url", GATEWAY)
    monkeypatch.setattr(settings, "llm_base_url", "")
    monkeypatch.setattr(settings, "llm_api_key", "internal-gateway-key")


@pytest.mark.parametrize("change", [
    {"provider": "openai"},
    {"provider": "gemini"},
    {"provider": "openai", "base_url": ""},
    {"provider": "openai", "base_url": "   "},
    {"provider": "openai", "api_key": "internal-gateway-key"},
    {"provider": " openai ", "api_key": " internal-gateway-key "},
    {"provider": "gemini", "base_url": "https://elsewhere.example.com"},  # gemini reads no base URL: the key goes to Google
], ids=repr)
async def test_leaving_a_gateway_without_a_new_key_is_refused(client, on_a_gateway, no_call, monkeypatch, change):
    """The key was chosen for the gateway: with the URL gone it would go to the new vendor, in the save's own test."""
    gemini = AsyncMock()
    monkeypatch.setattr(llm_base, "_create_provider", gemini)
    save = AsyncMock()
    monkeypatch.setattr(LLMSettingsStore, "save_to_db", save)

    answer = await client.put("/api/settings/llm", json=change)

    assert answer.status_code == 422, answer.text
    error = answer.json()["error"]
    assert (error["code"], error["field"]) == ("invalid_llm_setting", "api_key")
    assert "new" in error["message"] and "key" in error["message"]
    assert (settings.llm_provider, settings.llm_anthropic_base_url) == ("anthropic", GATEWAY)
    assert settings.llm_api_key == "internal-gateway-key"
    gemini.assert_not_called()
    OpenAIProvider.complete.assert_not_called()
    AnthropicProvider.complete.assert_not_called()
    save.assert_not_called()


async def test_a_refused_change_leaves_the_other_fields_too(client, on_a_gateway, no_call, monkeypatch):
    monkeypatch.setattr(settings, "llm_model", "a-model")
    monkeypatch.setattr(settings, "llm_fallback_provider", "")

    answer = await client.put("/api/settings/llm", json={"provider": "openai", "model": "b", "fallback_provider": "gemini", "background_agents_enabled": False})

    assert answer.status_code == 422
    assert (settings.llm_model, settings.llm_fallback_provider, settings.llm_background_agents_enabled) == ("a-model", "", True)


@pytest.mark.parametrize(("change", "key"), [
    ({"provider": "openai", "api_key": "sk-new"}, "sk-new"),
    ({"provider": "openai", "base_url": "https://other-gateway.example.com/v1"}, "internal-gateway-key"),  # named: the admin chose it
    ({"provider": "openai", "api_key": ""}, ""),  # no key left to send
], ids=repr)
async def test_leaving_a_gateway_with_a_key_or_a_url_named_goes_ahead(client, on_a_gateway, no_call, change, key):
    answer = await client.put("/api/settings/llm", json=change)

    assert answer.status_code == 200, answer.text
    assert settings.llm_provider == "openai"
    assert settings.llm_anthropic_base_url == ""
    assert settings.llm_api_key == key


async def test_a_change_of_provider_with_no_url_in_use_goes_ahead(client, no_call, monkeypatch):
    monkeypatch.setattr(settings, "llm_provider", "anthropic")
    monkeypatch.setattr(settings, "llm_anthropic_base_url", "")
    monkeypatch.setattr(settings, "llm_base_url", LEFT_OVER)  # openai's, and this key never went there
    monkeypatch.setattr(settings, "llm_api_key", "a-key")

    assert (await client.put("/api/settings/llm", json={"provider": "openai"})).status_code == 200
    assert settings.llm_provider == "openai"


async def test_a_change_with_no_key_set_goes_ahead(client, on_a_gateway, no_call, monkeypatch):
    monkeypatch.setattr(settings, "llm_api_key", "")

    assert (await client.put("/api/settings/llm", json={"provider": "openai"})).status_code == 200
    assert settings.llm_provider == "openai"


async def test_leaving_gemini_with_a_url_it_never_read_goes_ahead(client, no_call, monkeypatch):
    monkeypatch.setattr(settings, "llm_provider", "gemini")
    monkeypatch.setattr(settings, "llm_base_url", LEFT_OVER)
    monkeypatch.setattr(settings, "llm_api_key", "a-key")

    assert (await client.put("/api/settings/llm", json={"provider": "anthropic"})).status_code == 200
    assert settings.llm_base_url == ""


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


async def _saved_urls() -> tuple[str, str]:
    result = await storage.db.execute("SELECT base_url, anthropic_base_url FROM llm_settings WHERE id = 1")
    return tuple(await result.fetchone())


@pytest.mark.parametrize(("provider", "stale_column", "setting"), [
    ("anthropic", "base_url", "llm_base_url"),
    ("openai", "anthropic_base_url", "llm_anthropic_base_url"),
    ("gemini", "base_url", "llm_base_url"),  # it reads no URL, so neither column is its own
    ("gemini", "anthropic_base_url", "llm_anthropic_base_url"),
])
async def test_a_saved_url_for_the_other_provider_isnt_applied(provider, stale_column, setting, monkeypatch, caplog):
    """It can't be seen or cleared under this provider, and a fallback to the other would send the key there."""
    monkeypatch.setattr(settings, setting, "")
    await _row_with(provider, LEFT_OVER if stale_column == "base_url" else "", LEFT_OVER if stale_column != "base_url" else "")

    with caplog.at_level(logging.WARNING):
        assert await LLMSettingsStore().load_from_db(storage.db) is True

    assert getattr(settings, setting) == ""
    warned = [record.getMessage() for record in caplog.records if "another provider" in record.getMessage()]
    assert len(warned) == 1
    assert LEFT_OVER not in caplog.text and "127.0.0.1" not in caplog.text


async def test_the_next_save_drops_it_from_the_row():
    await _row_with("anthropic", LEFT_OVER, "https://gateway.example.com/a")
    assert await LLMSettingsStore().load_from_db(storage.db) is True

    await LLMSettingsStore().save_to_db()

    assert await _saved_urls() == ("", "https://gateway.example.com/a")


async def test_under_gemini_the_next_save_drops_both(monkeypatch):
    monkeypatch.setattr(settings, "llm_base_url", "")
    monkeypatch.setattr(settings, "llm_anthropic_base_url", "")
    await _row_with("gemini", LEFT_OVER, "https://gateway.example.com/a")
    assert await LLMSettingsStore().load_from_db(storage.db) is True

    await LLMSettingsStore().save_to_db()

    assert await _saved_urls() == ("", "")


@pytest.mark.parametrize("provider", ["anthropic", "gemini"])
async def test_a_fallback_uses_its_vendors_own_server_after_a_stale_row(key_and_model, monkeypatch, provider):  # noqa: F811
    monkeypatch.setattr(settings, "llm_base_url", "")
    await _row_with(provider, LEFT_OVER, "")
    assert await LLMSettingsStore().load_from_db(storage.db) is True

    assert str(OpenAIProvider()._client.base_url).startswith("https://api.openai.com")


async def test_a_row_with_only_its_own_url_says_nothing(monkeypatch, caplog):
    await _row_with("anthropic", "", "https://gateway.example.com/a")

    with caplog.at_level(logging.WARNING):
        assert await LLMSettingsStore().load_from_db(storage.db) is True

    assert settings.llm_anthropic_base_url == "https://gateway.example.com/a"
    assert "another provider" not in caplog.text


@pytest.mark.parametrize("provider", ["anthropic", "gemini"])
async def test_the_environments_url_for_the_other_provider_is_the_operators(monkeypatch, provider):
    """An env setting is the operator's own: a saved row doesn't override it, and a save doesn't write it into the row."""
    monkeypatch.setattr(settings, "llm_base_url", "https://env-gateway.example.com/v1")
    await _row_with(provider, LEFT_OVER, "")

    assert await LLMSettingsStore().load_from_db(storage.db) is True
    assert settings.llm_base_url == "https://env-gateway.example.com/v1"

    await LLMSettingsStore().save_to_db()
    assert settings.llm_base_url == "https://env-gateway.example.com/v1"
    assert await _saved_urls() == ("", "")


async def test_gemini_has_no_base_url_to_show_or_set(client, monkeypatch):
    """Whatever the openai or anthropic setting holds, it isn't Gemini's."""
    monkeypatch.setattr(settings, "llm_provider", "gemini")
    monkeypatch.setattr(settings, "llm_api_key", "")
    monkeypatch.setattr(settings, "llm_base_url", "https://env-gateway.example.com/v1")

    data = (await client.get("/api/settings/llm")).json()["data"]
    assert (data["base_url"], data["base_url_set"]) == ("", False)

    answer = await client.put("/api/settings/llm", json={"base_url": "https://elsewhere.example.com"})
    assert answer.status_code == 422
    assert (answer.json()["error"]["code"], answer.json()["error"]["field"]) == ("invalid_base_url", "base_url")
    assert settings.llm_base_url == "https://env-gateway.example.com/v1"

    assert (await client.put("/api/settings/llm", json={"base_url": ""})).status_code == 200
    assert settings.llm_base_url == "https://env-gateway.example.com/v1"


ENV_ANTHROPIC = "https://env-anth.example.com"
ENV_OPENAI = "https://env-openai.example.com/v1"


def _environment_says(monkeypatch, *, anthropic: str = "", openai: str = "") -> None:
    """What the process started with: in the settings, and what a change of provider goes back to."""
    for setting, value in (("llm_anthropic_base_url", anthropic), ("llm_base_url", openai)):
        monkeypatch.setitem(ENVIRONMENT_BASE_URLS, setting, value)
        monkeypatch.setattr(settings, setting, value)


async def _after_a_restart() -> tuple[str, str]:
    """The base URLs a new process would hold: the environment's, then what the row says."""
    settings.llm_base_url = ENVIRONMENT_BASE_URLS["llm_base_url"]
    settings.llm_anthropic_base_url = ENVIRONMENT_BASE_URLS["llm_anthropic_base_url"]
    assert await LLMSettingsStore().load_from_db(storage.db) is True
    return settings.llm_base_url, settings.llm_anthropic_base_url


async def test_a_change_of_provider_leaves_the_environments_url_for_another(client, no_call, monkeypatch):
    """The same saved settings send a fallback to the same place before a restart and after one."""
    _environment_says(monkeypatch, anthropic=ENV_ANTHROPIC)
    monkeypatch.setattr(settings, "llm_provider", "gemini")
    monkeypatch.setattr(settings, "llm_fallback_provider", "anthropic")
    monkeypatch.setattr(settings, "llm_api_key", "a-key")

    answer = await client.put("/api/settings/llm", json={"provider": "openai", "api_key": "sk-new"})

    assert answer.status_code == 200, answer.text
    assert settings.llm_anthropic_base_url == ENV_ANTHROPIC
    assert await _saved_urls() == ("", "")
    assert await _after_a_restart() == ("", ENV_ANTHROPIC)


async def test_leaving_a_saved_url_goes_back_to_the_environments(client, no_call, monkeypatch):
    """The row's URL took the variable's place while that provider was saved. Once it isn't, the variable is back, as at a restart."""
    _environment_says(monkeypatch, anthropic=ENV_ANTHROPIC)
    monkeypatch.setattr(settings, "llm_provider", "anthropic")
    monkeypatch.setattr(settings, "llm_anthropic_base_url", GATEWAY)
    monkeypatch.setattr(settings, "llm_api_key", "a-key")

    answer = await client.put("/api/settings/llm", json={"provider": "openai", "api_key": "sk-new"})

    assert answer.status_code == 200, answer.text
    assert (settings.llm_base_url, settings.llm_anthropic_base_url) == ("", ENV_ANTHROPIC)
    assert await _after_a_restart() == ("", ENV_ANTHROPIC)


async def test_the_new_providers_own_saved_url_takes_the_place_of_its_variable(client, no_call, monkeypatch):
    """Empty once saved, as the configuration guide says, and the same after a restart: a new key doesn't follow it."""
    _environment_says(monkeypatch, openai=ENV_OPENAI)
    monkeypatch.setattr(settings, "llm_provider", "anthropic")
    monkeypatch.setattr(settings, "llm_api_key", "a-key")

    answer = await client.put("/api/settings/llm", json={"provider": "openai", "api_key": "sk-new"})

    assert answer.status_code == 200, answer.text
    assert answer.json()["data"]["base_url_set"] is False
    assert settings.llm_base_url == ""
    assert await _after_a_restart() == ("", "")


async def test_a_url_named_for_the_new_provider_is_the_same_after_a_restart(client, no_call, monkeypatch):
    _environment_says(monkeypatch, anthropic=ENV_ANTHROPIC)
    monkeypatch.setattr(settings, "llm_provider", "gemini")
    monkeypatch.setattr(settings, "llm_api_key", "a-key")

    answer = await client.put("/api/settings/llm", json={"provider": "openai", "base_url": "https://named.example.com/v1", "api_key": "sk-new"})

    assert answer.status_code == 200, answer.text
    assert await _saved_urls() == ("https://named.example.com/v1", "")
    assert await _after_a_restart() == ("https://named.example.com/v1", ENV_ANTHROPIC)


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
