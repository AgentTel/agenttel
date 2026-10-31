"""LLM Settings Store — persists LLM configuration to PostgreSQL.

API key is encrypted at rest using Fernet derived from JWT_SECRET_KEY via HKDF
(``platform/secret_box.py``, purpose ``LLM_API_KEY``). Follows the singleton pattern established by LLMKillswitch.
"""

from __future__ import annotations

import logging

from cryptography.fernet import Fernet, InvalidToken

from agenttel_server.config import PLACEHOLDER_SECRETS, settings
from agenttel_server.platform import secret_box
from agenttel_server.platform.llm.base_url import (
    base_url_setting,
    provider_base_url,
    saved_base_urls,
)

logger = logging.getLogger(__name__)


class LLMSettingsStore:
    """Persists LLM configuration (provider, model, base URL, API key) to PostgreSQL.

    API key is encrypted at rest using Fernet derived from JWT_SECRET_KEY.

    Load precedence on startup:
    1. Load from DB
    2. If DB has a non-empty api_key_encrypted, use DB values (overrides env vars)
    3. If DB is empty/default, fall back to env vars (first-time setup)
    """

    def __init__(self) -> None:
        self._loaded: bool = False

    async def load_from_db(self, db: object) -> bool:
        """Load settings from DB on startup. Returns True if DB had settings."""
        try:
            result = await db.execute(  # type: ignore[union-attr]
                "SELECT provider, model, api_key_encrypted, fallback_provider, "
                "background_agents_enabled, base_url, anthropic_base_url "
                "FROM llm_settings WHERE id = 1",
            )
            row = await result.fetchone()
            if row is None:
                logger.info("No LLM settings in DB — using env vars")
                return False

            provider = row[0] or ""
            model = row[1] or ""
            api_key_encrypted = row[2] or ""
            fallback_provider = row[3] or ""
            # Column added later; tolerate older rows where it's NULL.
            background_agents_enabled = (
                bool(row[4]) if len(row) > 4 and row[4] is not None else True
            )
            base_url = (row[5] or "") if len(row) > 5 else ""
            # Its own column: a base_url saved before anthropic read one was never chosen for its key.
            saved_urls = {"llm_base_url": base_url, "llm_anthropic_base_url": (row[6] or "") if len(row) > 6 else ""}

            # The background-agents toggle applies even without an API key
            # configured (operators can pre-disable background agents before
            # they set up a key). Apply it first.
            settings.llm_background_agents_enabled = background_agents_enabled

            # Only override env vars if DB actually has a configured API key
            if not api_key_encrypted:
                logger.info("LLM settings in DB have no API key — using env vars")
                return False

            # Decrypt the API key
            try:
                api_key, from_placeholder = self._decrypt_with_fallback(api_key_encrypted)
            except (InvalidToken, Exception) as exc:
                logger.warning(
                    "Failed to decrypt LLM API key from DB (%s) — using env vars",
                    type(exc).__name__,
                )
                return False
            if from_placeholder:
                await db.execute(  # type: ignore[union-attr]
                    "UPDATE llm_settings SET api_key_encrypted = $1 WHERE id = 1",
                    (self._encrypt(api_key),),
                )
                await db.commit()  # type: ignore[union-attr]
                logger.info("LLM API key re-encrypted with the current JWT secret")

            # Apply DB values to in-memory settings
            settings.llm_provider = provider
            settings.llm_model = model
            settings.llm_api_key = api_key
            settings.llm_fallback_provider = fallback_provider
            # A saved base URL belongs only to the saved provider: another's can't be seen or
            # cleared under this one, and a fallback would send the key to it. A provider that
            # reads none has none of its own. What the environment set for another stays: that
            # is the operator's own.
            own_setting = base_url_setting(provider)
            if own_setting:
                setattr(settings, own_setting, saved_urls[own_setting])
            if any(url for setting, url in saved_urls.items() if setting != own_setting):
                logger.warning(
                    "A saved LLM base URL for another provider isn't used: a base URL belongs only to the saved "
                    "provider (%s). The next save of the LLM settings removes it",
                    provider,
                )
            self._loaded = True

            logger.info(
                "LLM settings loaded from DB: provider=%s model=%s base_url=%s fallback=%s "
                "background_agents_enabled=%s",
                provider,
                model or "(default)",
                "(set)" if provider_base_url(provider) else "(default)",  # a gateway can take its key in the path or query
                fallback_provider or "(none)",
                background_agents_enabled,
            )
            return True

        except Exception:
            logger.debug("Could not load LLM settings from DB", exc_info=True)
            return False

    async def save_to_db(self) -> None:
        """Persist current in-memory settings to DB."""
        from agenttel_server.data.storage import storage

        api_key_encrypted = ""
        if settings.llm_api_key:
            api_key_encrypted = self._encrypt(settings.llm_api_key)
        urls = saved_base_urls(settings.llm_provider, {
            "llm_base_url": settings.llm_base_url,
            "llm_anthropic_base_url": settings.llm_anthropic_base_url,
        })

        await storage.db.execute(
            """UPDATE llm_settings
               SET provider = $1,
                   model = $2,
                   api_key_encrypted = $3,
                   fallback_provider = $4,
                   background_agents_enabled = $5,
                   base_url = $6,
                   anthropic_base_url = $7,
                   updated_at = now()
               WHERE id = 1""",
            (
                settings.llm_provider,
                settings.llm_model,
                api_key_encrypted,
                settings.llm_fallback_provider,
                settings.llm_background_agents_enabled,
                urls["llm_base_url"],
                urls["llm_anthropic_base_url"],
            ),
        )
        await storage.db.commit()
        logger.info("LLM settings persisted to DB")

    @property
    def loaded_from_db(self) -> bool:
        """Whether settings were successfully loaded from DB on startup."""
        return self._loaded

    # -- Encryption helpers --------------------------------------------------

    @staticmethod
    def _get_fernet(secret: str | None = None) -> Fernet:
        """Derive Fernet key from JWT_SECRET_KEY (or ``secret``) using HKDF."""
        return secret_box.fernet(secret_box.LLM_API_KEY, settings.jwt_secret_key if secret is None else secret)

    @classmethod
    def _encrypt(cls, plaintext: str) -> str:
        """Encrypt a string using Fernet. Returns base64-encoded ciphertext."""
        f = cls._get_fernet()
        return f.encrypt(plaintext.encode("utf-8")).decode("utf-8")

    @classmethod
    def _decrypt(cls, ciphertext: str) -> str:
        """Decrypt a Fernet-encrypted string."""
        f = cls._get_fernet()
        return f.decrypt(ciphertext.encode("utf-8")).decode("utf-8")

    @classmethod
    def _decrypt_with_fallback(cls, ciphertext: str) -> tuple[str, bool]:
        """Decrypt with the current secret, else with an old placeholder secret.

        Installs from before secrets were generated on first start ran with
        a placeholder JWT_SECRET_KEY, so their saved key was encrypted under
        it. Returns (plaintext, True) when a placeholder decrypted it, so the
        caller re-encrypts it under the current secret. Raises InvalidToken
        when nothing decrypts it.
        """
        try:
            return cls._decrypt(ciphertext), False
        except InvalidToken:
            for placeholder in sorted(PLACEHOLDER_SECRETS):
                try:
                    plaintext = cls._get_fernet(placeholder).decrypt(ciphertext.encode("utf-8"))
                except InvalidToken:
                    continue
                return plaintext.decode("utf-8"), True
            raise


# ---------------------------------------------------------------------------
# Module-level singleton
# ---------------------------------------------------------------------------

_settings_store: LLMSettingsStore | None = None


def get_settings_store() -> LLMSettingsStore:
    """Return the global LLMSettingsStore singleton."""
    global _settings_store
    if _settings_store is None:
        _settings_store = LLMSettingsStore()
    return _settings_store
