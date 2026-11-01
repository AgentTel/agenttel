"""A base URL decides where the API key goes, so it belongs to one provider.

    LLM_BASE_URL or the saved base_url ─────▶ the openai provider's, never anthropic's
    LLM_ANTHROPIC_BASE_URL or its column ───▶ the anthropic provider's
    a PUT that changes provider, no base_url ▶ neither is kept: a new key can't follow an old URL
    a PUT that moves the saved key, typing none ▶ a 422: where the key goes changes only when asked
    a PUT that changes provider, no key left ▶ the environment's: a row with no key isn't read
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

    answer = await client.put("/api/settings/llm", json={"provider": "anthropic", "base_url": "https://gateway.example.com/anthropic", "api_key": "a-key"})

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


OTHER_GATEWAY = "https://other-gateway.example.com/v1"
MOVES_THE_KEY = [
    {"provider": "openai"},
    {"provider": "gemini"},
    {"provider": " openai "},
    {"provider": "openai", "base_url": ""},
    {"provider": "openai", "base_url": "   "},
    {"provider": "openai", "base_url": OTHER_GATEWAY},
    {"base_url": ""},
    {"base_url": "   "},
    {"base_url": OTHER_GATEWAY},
    {"base_url": OTHER_GATEWAY, "model": "another-model"},
    {"fallback_provider": "openai"},  # when the provider fails, the saved key goes to the fallback's server
    {"fallback_provider": " gemini "},
    {"fallback_provider": "openai", "model": "another-model"},
]


@pytest.mark.parametrize("change", MOVES_THE_KEY, ids=repr)
async def test_moving_the_saved_key_without_typing_one_is_refused(client, on_a_gateway, no_call, monkeypatch, change):
    """The key was chosen for where it goes now, and the save's own connection test would send it to the new place."""
    create = AsyncMock()
    monkeypatch.setattr(llm_base, "_create_provider", create)
    save = AsyncMock()
    monkeypatch.setattr(LLMSettingsStore, "save_to_db", save)

    answer = await client.put("/api/settings/llm", json=change)

    assert answer.status_code == 422, answer.text
    error = answer.json()["error"]
    assert (error["code"], error["field"]) == ("invalid_llm_setting", "api_key")
    assert "where the saved API key goes" in error["message"] and "type the key" in error["message"]
    assert (settings.llm_provider, settings.llm_anthropic_base_url) == ("anthropic", GATEWAY)
    assert settings.llm_api_key == "internal-gateway-key"
    create.assert_not_called()
    OpenAIProvider.complete.assert_not_called()
    AnthropicProvider.complete.assert_not_called()
    save.assert_not_called()


async def test_two_requests_cant_get_past_it(client, on_a_gateway, no_call):
    """Clearing the URL first used to send the key to the vendor at once, and then a change of provider was free."""
    assert (await client.put("/api/settings/llm", json={"base_url": ""})).status_code == 422
    assert (await client.put("/api/settings/llm", json={"provider": "openai"})).status_code == 422
    AnthropicProvider.complete.assert_not_called()
    OpenAIProvider.complete.assert_not_called()


@pytest.mark.parametrize("change", [{"provider": "openai"}, {"provider": "gemini"}, {"base_url": OTHER_GATEWAY}], ids=repr)
async def test_it_holds_with_no_url_in_use_too(client, no_call, monkeypatch, change):
    """One rule: a key on a vendor's own server doesn't move to another server unasked either."""
    monkeypatch.setattr(settings, "llm_provider", "anthropic")
    monkeypatch.setattr(settings, "llm_anthropic_base_url", "")
    monkeypatch.setattr(settings, "llm_api_key", "a-key")

    answer = await client.put("/api/settings/llm", json=change)

    assert answer.status_code == 422, answer.text
    assert answer.json()["error"]["field"] == "api_key"
    assert (settings.llm_provider, settings.llm_anthropic_base_url) == ("anthropic", "")


async def test_it_holds_for_a_url_from_the_environment(client, on_a_gateway, no_call, monkeypatch):
    monkeypatch.setitem(ENVIRONMENT_BASE_URLS, "llm_anthropic_base_url", GATEWAY)

    assert (await client.put("/api/settings/llm", json={"base_url": ""})).status_code == 422
    assert settings.llm_anthropic_base_url == GATEWAY


async def test_a_refused_change_leaves_the_other_fields_too(client, on_a_gateway, no_call, monkeypatch):
    monkeypatch.setattr(settings, "llm_model", "a-model")
    monkeypatch.setattr(settings, "llm_fallback_provider", "")

    answer = await client.put("/api/settings/llm", json={"provider": "openai", "model": "b", "fallback_provider": "gemini", "background_agents_enabled": False})

    assert answer.status_code == 422
    assert (settings.llm_model, settings.llm_fallback_provider, settings.llm_background_agents_enabled) == ("a-model", "", True)


@pytest.mark.parametrize(("change", "provider", "url", "key"), [
    ({"provider": "openai", "api_key": "sk-new"}, "openai", "", "sk-new"),
    ({"provider": "openai", "base_url": OTHER_GATEWAY, "api_key": "sk-new"}, "openai", "", "sk-new"),
    ({"base_url": "", "api_key": "sk-new"}, "anthropic", "", "sk-new"),
    ({"base_url": OTHER_GATEWAY, "api_key": "sk-new"}, "anthropic", OTHER_GATEWAY, "sk-new"),
    # Typing it is the deliberate act, even when it is the key already saved.
    ({"provider": "openai", "api_key": "internal-gateway-key"}, "openai", "", "internal-gateway-key"),
    ({"provider": " openai ", "api_key": " internal-gateway-key "}, "openai", "", "internal-gateway-key"),
    ({"base_url": "", "api_key": "internal-gateway-key"}, "anthropic", "", "internal-gateway-key"),
    ({"provider": "openai", "api_key": ""}, "openai", "", ""),  # no key left to send
    ({"base_url": "", "api_key": "  "}, "anthropic", "", ""),
], ids=repr)
async def test_typing_the_key_in_the_same_request_goes_ahead(client, on_a_gateway, no_call, change, provider, url, key):
    answer = await client.put("/api/settings/llm", json=change)

    assert answer.status_code == 200, answer.text
    assert settings.llm_provider == provider
    assert settings.llm_anthropic_base_url == url
    assert settings.llm_api_key == key
    called = OpenAIProvider.complete.await_count + AnthropicProvider.complete.await_count
    assert called == (1 if key else 0)  # the connection test goes where the key was typed for


@pytest.mark.parametrize("masked", ["abcdefgh...wxyz", "…wxyz", "***"], ids=repr)
@pytest.mark.parametrize("change", [{"provider": "openai"}, {"base_url": ""}], ids=repr)
async def test_a_masked_key_isnt_a_typed_key(client, on_a_gateway, no_call, change, masked):
    answer = await client.put("/api/settings/llm", json={**change, "api_key": masked})

    assert answer.status_code == 422
    assert answer.json()["error"]["field"] == "api_key"
    assert "masked" in answer.json()["error"]["message"]
    assert (settings.llm_provider, settings.llm_anthropic_base_url, settings.llm_api_key) == ("anthropic", GATEWAY, "internal-gateway-key")


@pytest.mark.parametrize("change", MOVES_THE_KEY, ids=repr)
async def test_with_no_key_stored_there_is_nothing_to_protect(client, on_a_gateway, no_call, monkeypatch, change):
    monkeypatch.setattr(settings, "llm_api_key", "")

    assert (await client.put("/api/settings/llm", json=change)).status_code == 200


@pytest.mark.parametrize("change", [
    {"provider": "anthropic"},
    {"base_url": GATEWAY},
    {"base_url": f"  {GATEWAY}/ "},
    {"provider": "anthropic", "base_url": GATEWAY},
    {"model": "another-model"},
    {"background_agents_enabled": False},
], ids=repr)
async def test_what_doesnt_move_the_key_needs_no_key(client, on_a_gateway, no_call, change):
    answer = await client.put("/api/settings/llm", json=change)

    assert answer.status_code == 200, answer.text
    assert (settings.llm_provider, settings.llm_anthropic_base_url) == ("anthropic", GATEWAY)


@pytest.mark.parametrize("change", [{"fallback_provider": "openai"}, {"fallback_provider": " openai "}, {"fallback_provider": ""}], ids=repr)
async def test_keeping_or_clearing_a_fallback_moves_no_key(client, on_a_gateway, no_call, monkeypatch, change):
    monkeypatch.setattr(settings, "llm_fallback_provider", "openai")

    answer = await client.put("/api/settings/llm", json=change)

    assert answer.status_code == 200, answer.text
    assert settings.llm_fallback_provider == change["fallback_provider"].strip()
    assert settings.llm_api_key == "internal-gateway-key"


async def test_a_fallback_goes_ahead_with_the_key_typed_and_its_connection_test_stays_on_the_primary(client, on_a_gateway, no_call):
    answer = await client.put("/api/settings/llm", json={"fallback_provider": "openai", "api_key": "internal-gateway-key"})

    assert answer.status_code == 200, answer.text
    assert settings.llm_fallback_provider == "openai"
    assert AnthropicProvider.complete.await_count == 1
    assert OpenAIProvider.complete.await_count == 0


async def test_a_new_fallback_with_no_key_typed_leaves_the_key_where_it_was(client, provider_server, monkeypatch):  # noqa: F811
    """The input that sent the key elsewhere: a gateway as the primary, a fallback chosen, and the gateway then failing."""
    _environment_says(monkeypatch, openai=f"{provider_server.origin}/v1")
    monkeypatch.setattr(settings, "llm_provider", "anthropic")
    monkeypatch.setattr(settings, "llm_anthropic_base_url", GATEWAY)
    monkeypatch.setattr(settings, "llm_api_key", "a-key")
    monkeypatch.setattr(AnthropicProvider, "complete", AsyncMock())

    answer = await client.put("/api/settings/llm", json={"fallback_provider": "openai"})

    assert answer.status_code == 422, answer.text
    assert settings.llm_fallback_provider == ""
    assert provider_server.arrived == []


@pytest.mark.parametrize("stored", ["https://gateway.example.com/anthropic/", "https://user:pw@gateway.example.com/anthropic"], ids=repr)
async def test_sending_back_a_saved_url_as_it_is_shown_doesnt_move_the_key(client, on_a_gateway, no_call, monkeypatch, stored):
    """An older value isn't written as a new one is, and what a screen shows goes to the same server."""
    monkeypatch.setattr(settings, "llm_anthropic_base_url", stored)

    assert (await client.put("/api/settings/llm", json={"base_url": GATEWAY})).status_code == 200


@pytest.mark.parametrize("stored", ["not a url", "http://"], ids=repr)
async def test_clearing_a_url_that_cant_be_read_still_moves_the_key(client, on_a_gateway, no_call, monkeypatch, stored):
    """It is null on the screen, but the provider's client still gets it, and clearing it sends the key to the vendor."""
    monkeypatch.setattr(settings, "llm_anthropic_base_url", stored)

    answer = await client.put("/api/settings/llm", json={"base_url": ""})

    assert answer.status_code == 422, answer.text
    assert answer.json()["error"]["field"] == "api_key"
    assert settings.llm_anthropic_base_url == stored


async def test_a_url_for_a_provider_that_reads_none_says_so_first(client, on_a_gateway, no_call):
    """Typing the key wouldn't help: gemini reads no base URL."""
    answer = await client.put("/api/settings/llm", json={"provider": "gemini", "base_url": "https://elsewhere.example.com"})

    assert answer.status_code == 422
    assert (answer.json()["error"]["code"], answer.json()["error"]["field"]) == ("invalid_base_url", "base_url")
    assert settings.llm_provider == "anthropic"


async def test_a_change_of_provider_with_no_key_stored_needs_none(client, on_a_gateway, no_call, monkeypatch):
    monkeypatch.setattr(settings, "llm_api_key", "")

    assert (await client.put("/api/settings/llm", json={"provider": "openai"})).status_code == 200
    assert settings.llm_provider == "openai"


async def test_leaving_gemini_clears_what_a_row_could_have_held(client, no_call, monkeypatch):
    monkeypatch.setattr(settings, "llm_provider", "gemini")
    monkeypatch.setattr(settings, "llm_base_url", LEFT_OVER)
    monkeypatch.setattr(settings, "llm_api_key", "a-key")

    assert (await client.put("/api/settings/llm", json={"provider": "anthropic", "api_key": "sk-ant-new"})).status_code == 200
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

    await client.put("/api/settings/llm", json={"base_url": "https://gateway.example.com/a", "api_key": "a-key"})
    assert settings.llm_anthropic_base_url == "https://gateway.example.com/a"
    assert settings.llm_base_url == LEFT_OVER

    await client.put("/api/settings/llm", json={"base_url": "", "api_key": "a-key"})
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


async def test_with_no_key_saved_changing_provider_and_back_keeps_the_operators_gateway(client, provider_server, monkeypatch):  # noqa: F811
    """A row with no key isn't read, so memory stays what a restart reads, and the first key typed goes to the operator's gateway."""
    gateway = f"{provider_server.origin}/v1"
    _environment_says(monkeypatch, openai=gateway)
    monkeypatch.setattr(settings, "llm_provider", "openai")
    monkeypatch.setattr(settings, "llm_model", "a-model")
    monkeypatch.setattr(settings, "llm_api_key", "")

    assert (await client.put("/api/settings/llm", json={"provider": "anthropic"})).status_code == 200
    assert (settings.llm_base_url, settings.llm_anthropic_base_url) == (gateway, "")
    assert (await client.put("/api/settings/llm", json={"provider": "openai"})).status_code == 200
    assert (settings.llm_base_url, settings.llm_anthropic_base_url) == (gateway, "")
    assert await LLMSettingsStore().load_from_db(storage.db) is False, "a row with no key isn't read"
    assert (settings.llm_base_url, settings.llm_anthropic_base_url) == (gateway, "")

    answer = await client.put("/api/settings/llm", json={"api_key": "OPKEY"})

    assert answer.status_code == 200, answer.text
    assert provider_server.arrived, "the key's connection test went to the operator's gateway"
    assert (await _saved_urls())[0] == gateway
    assert await _after_a_restart() == (gateway, "")


@pytest.mark.parametrize(("to", "environment"), [("anthropic", {"anthropic": ENV_ANTHROPIC}), ("openai", {"openai": ENV_OPENAI})], ids=repr)
@pytest.mark.parametrize("request_more", [{}, {"api_key": ""}, {"api_key": "   "}], ids=repr)
async def test_with_no_key_left_the_new_providers_setting_is_the_environments(client, no_call, monkeypatch, to, environment, request_more):
    """Nothing saved, or the key unset in the same request: either way the row won't be read."""
    _environment_says(monkeypatch, **environment)
    monkeypatch.setattr(settings, "llm_provider", "gemini")
    monkeypatch.setattr(settings, "llm_api_key", "a-key" if request_more else "")

    assert (await client.put("/api/settings/llm", json={"provider": to, **request_more})).status_code == 200

    assert (settings.llm_anthropic_base_url, settings.llm_base_url) == (environment.get("anthropic", ""), environment.get("openai", ""))


async def test_with_no_key_saved_a_url_named_in_the_request_still_wins(client, no_call, monkeypatch):
    _environment_says(monkeypatch, anthropic=ENV_ANTHROPIC)
    monkeypatch.setattr(settings, "llm_provider", "openai")
    monkeypatch.setattr(settings, "llm_api_key", "")

    assert (await client.put("/api/settings/llm", json={"provider": "anthropic", "base_url": GATEWAY})).status_code == 200

    assert settings.llm_anthropic_base_url == GATEWAY


async def test_a_key_typed_with_the_change_of_provider_starts_the_row_that_will_be_read(client, no_call, monkeypatch):
    """A first key and a new provider: the row is read from here on, and it names no URL, so the new provider has none."""
    _environment_says(monkeypatch, anthropic=ENV_ANTHROPIC)
    monkeypatch.setattr(settings, "llm_provider", "openai")
    monkeypatch.setattr(settings, "llm_api_key", "")

    assert (await client.put("/api/settings/llm", json={"provider": "anthropic", "api_key": "sk-ant-first"})).status_code == 200

    assert settings.llm_anthropic_base_url == ""
    assert await _after_a_restart() == ("", "")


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
