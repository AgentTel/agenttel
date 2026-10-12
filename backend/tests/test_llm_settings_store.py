"""Tests for LLM settings store: encrypt/decrypt, load/save, env var fallback."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agenttel_server.platform.llm.settings_store import LLMSettingsStore, get_settings_store


class TestEncryptDecrypt:
    """Fernet encrypt/decrypt round-trip."""

    def test_round_trip(self):
        plaintext = "sk-ant-api03-test-key-1234567890"
        encrypted = LLMSettingsStore._encrypt(plaintext)
        assert encrypted != plaintext
        decrypted = LLMSettingsStore._decrypt(encrypted)
        assert decrypted == plaintext

    def test_empty_string_round_trip(self):
        encrypted = LLMSettingsStore._encrypt("")
        assert LLMSettingsStore._decrypt(encrypted) == ""

    def test_different_encryptions_differ(self):
        """Fernet includes a timestamp so two encryptions of the same
        plaintext produce different ciphertexts."""
        a = LLMSettingsStore._encrypt("same-key")
        b = LLMSettingsStore._encrypt("same-key")
        assert a != b  # Fernet includes timestamp nonce
        assert LLMSettingsStore._decrypt(a) == LLMSettingsStore._decrypt(b)

    def test_wrong_key_fails(self):
        from cryptography.fernet import InvalidToken

        encrypted = LLMSettingsStore._encrypt("my-secret")
        # Change jwt_secret_key to simulate different key
        with patch("agenttel_server.platform.llm.settings_store.settings") as mock_settings:
            mock_settings.jwt_secret_key = "completely-different-secret"
            with pytest.raises(InvalidToken):
                LLMSettingsStore._decrypt(encrypted)


class TestLoadFromDB:
    """Test loading settings from DB."""

    @pytest.mark.asyncio
    async def test_load_with_encrypted_key(self):
        store = LLMSettingsStore()
        api_key = "sk-test-key-12345"

        # Encrypt using the real settings (same key used for both encrypt + decrypt)
        encrypted = LLMSettingsStore._encrypt(api_key)

        mock_row = MagicMock()
        mock_row.__getitem__ = lambda self, i: [
            "openai", "gpt-4", encrypted, "anthropic"
        ][i]
        mock_result = AsyncMock()
        mock_result.fetchone = AsyncMock(return_value=mock_row)
        mock_db = AsyncMock()
        mock_db.execute = AsyncMock(return_value=mock_result)

        # Don't patch settings — use the real settings object so
        # the same jwt_secret_key is used for encrypt and decrypt.
        from agenttel_server.config import settings as real_settings

        old_provider = real_settings.llm_provider
        old_model = real_settings.llm_model
        old_key = real_settings.llm_api_key
        old_fallback = real_settings.llm_fallback_provider
        try:
            loaded = await store.load_from_db(mock_db)
            assert loaded is True
            assert store.loaded_from_db is True
            assert real_settings.llm_provider == "openai"
            assert real_settings.llm_model == "gpt-4"
            assert real_settings.llm_api_key == api_key
            assert real_settings.llm_fallback_provider == "anthropic"
        finally:
            # Restore original settings
            real_settings.llm_provider = old_provider
            real_settings.llm_model = old_model
            real_settings.llm_api_key = old_key
            real_settings.llm_fallback_provider = old_fallback

    @pytest.mark.asyncio
    async def test_load_empty_key_falls_back_to_env(self):
        store = LLMSettingsStore()

        mock_row = MagicMock()
        mock_row.__getitem__ = lambda self, i: [
            "anthropic", "", "", ""
        ][i]
        mock_result = AsyncMock()
        mock_result.fetchone = AsyncMock(return_value=mock_row)
        mock_db = AsyncMock()
        mock_db.execute = AsyncMock(return_value=mock_result)

        loaded = await store.load_from_db(mock_db)
        assert loaded is False
        assert store.loaded_from_db is False

    @pytest.mark.asyncio
    async def test_load_no_row_falls_back_to_env(self):
        store = LLMSettingsStore()

        mock_result = AsyncMock()
        mock_result.fetchone = AsyncMock(return_value=None)
        mock_db = AsyncMock()
        mock_db.execute = AsyncMock(return_value=mock_result)

        loaded = await store.load_from_db(mock_db)
        assert loaded is False

    @pytest.mark.asyncio
    async def test_load_db_error_falls_back_to_env(self):
        store = LLMSettingsStore()

        mock_db = AsyncMock()
        mock_db.execute = AsyncMock(side_effect=RuntimeError("DB down"))

        loaded = await store.load_from_db(mock_db)
        assert loaded is False

    @pytest.mark.asyncio
    async def test_load_decrypt_failure_falls_back_to_env(self):
        store = LLMSettingsStore()

        mock_row = MagicMock()
        mock_row.__getitem__ = lambda self, i: [
            "openai", "gpt-4", "invalid-ciphertext", ""
        ][i]
        mock_result = AsyncMock()
        mock_result.fetchone = AsyncMock(return_value=mock_row)
        mock_db = AsyncMock()
        mock_db.execute = AsyncMock(return_value=mock_result)

        loaded = await store.load_from_db(mock_db)
        assert loaded is False


class TestSaveToDB:
    """Test saving settings to DB."""

    @pytest.mark.asyncio
    async def test_save_persists_encrypted_key(self):
        store = LLMSettingsStore()

        mock_db = AsyncMock()
        mock_db.execute = AsyncMock()
        mock_db.commit = AsyncMock()

        mock_storage = MagicMock()
        mock_storage.db = mock_db

        with patch("agenttel_server.platform.llm.settings_store.settings") as mock_settings, \
             patch("agenttel_server.platform.llm.settings_store.storage", mock_storage, create=True), \
             patch("agenttel_server.data.storage.storage", mock_storage):
            mock_settings.jwt_secret_key = "change-me-in-production-use-a-real-secret"
            mock_settings.llm_provider = "anthropic"
            mock_settings.llm_model = "claude-sonnet-4-5-20250929"
            mock_settings.llm_api_key = "sk-ant-test"
            mock_settings.llm_fallback_provider = "openai"

            await store.save_to_db()

        mock_db.execute.assert_awaited_once()
        call_args = mock_db.execute.call_args
        params = call_args[0][1]
        assert params[0] == "anthropic"
        assert params[1] == "claude-sonnet-4-5-20250929"
        assert params[2] != ""  # encrypted, not empty
        assert params[2] != "sk-ant-test"  # not plaintext
        assert params[3] == "openai"
        mock_db.commit.assert_awaited_once()


class TestSingleton:
    """Test singleton accessor."""

    def test_get_settings_store_returns_same_instance(self):
        a = get_settings_store()
        b = get_settings_store()
        assert a is b
