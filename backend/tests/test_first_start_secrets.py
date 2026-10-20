"""First start: a generated JWT secret and admin password, never a shared default.

Each test starts workers against a new, empty database (``fresh_database_url``),
the way a fresh `docker compose up` does.
"""

from __future__ import annotations

import asyncio
import logging
import re
from contextlib import asynccontextmanager

import pytest
from pydantic import ValidationError

from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.storage import AuthStorage
from agenttel_server.config import PLACEHOLDER_SECRETS, Settings, settings
from agenttel_server.platform.llm.settings_store import LLMSettingsStore
from agenttel_server.platform.secrets_bootstrap import ensure_jwt_secret
from agenttel_server.platform.storage.postgres import PostgresStorage

BANNER = "created the admin account"


@asynccontextmanager
async def started_workers(url: str, count: int):
    """``count`` storages on ``url``, schema applied, as separate workers would have."""
    workers = [PostgresStorage(url, min_size=1, max_size=2) for _ in range(count)]
    await asyncio.gather(*(w.initialize() for w in workers))
    try:
        yield workers
    finally:
        for w in workers:
            await w.close()


async def _fetch(storage: PostgresStorage, sql: str) -> list:
    async with storage.db.execute(sql) as cur:
        return await cur.fetchall()


# --- JWT secret ---------------------------------------------------------------


async def test_unset_jwt_secret_is_generated_once_and_shared(fresh_database_url, monkeypatch):
    monkeypatch.setattr(settings, "jwt_secret_key", "")
    async with started_workers(fresh_database_url, 3) as workers:
        # All three see an empty secret and race to create it.
        await asyncio.gather(*(ensure_jwt_secret(w.db) for w in workers))
        rows = await _fetch(workers[0], "SELECT value FROM platform_secrets")
        assert len(rows) == 1
        generated = rows[0][0]
        assert len(generated) >= 32
        assert settings.jwt_secret_key == generated

        # A restart reads the stored secret instead of making a new one.
        monkeypatch.setattr(settings, "jwt_secret_key", "")
        await ensure_jwt_secret(workers[1].db)
        assert settings.jwt_secret_key == generated


async def test_configured_jwt_secret_is_used_and_nothing_is_stored(fresh_database_url, monkeypatch):
    monkeypatch.setattr(settings, "jwt_secret_key", "operator-chosen-secret-0123456789abcdef")
    async with started_workers(fresh_database_url, 1) as (worker,):
        await ensure_jwt_secret(worker.db)
        assert settings.jwt_secret_key == "operator-chosen-secret-0123456789abcdef"
        assert await _fetch(worker, "SELECT value FROM platform_secrets") == []


@pytest.mark.parametrize("placeholder", sorted(PLACEHOLDER_SECRETS))
def test_published_placeholder_secret_is_refused(placeholder):
    with pytest.raises(ValidationError, match="published placeholder"):
        Settings(jwt_secret_key=placeholder)


def test_config_errors_do_not_print_the_input():
    with pytest.raises(ValidationError) as err:
        Settings(jwt_secret_key="change-me-in-production", llm_api_key="sk-must-not-appear")
    assert "sk-must-not-appear" not in str(err.value)


def test_admin_as_admin_password_is_refused():
    with pytest.raises(ValidationError, match="DEFAULT_ADMIN_PASSWORD=admin"):
        Settings(default_admin_password="admin")


def test_unset_secrets_are_allowed_and_auth_is_on_by_default():
    s = Settings(jwt_secret_key="", default_admin_password="", auth_enabled=True)
    assert s.jwt_secret_key == ""
    assert Settings.model_fields["auth_enabled"].default is True
    assert Settings.model_fields["jwt_secret_key"].default == ""
    assert Settings.model_fields["default_admin_password"].default == ""


# --- First admin --------------------------------------------------------------


async def test_unset_admin_password_is_generated_and_shown_once(fresh_database_url, monkeypatch, caplog, capsys):
    monkeypatch.setattr(settings, "default_admin_password", "")
    caplog.set_level(logging.INFO, logger="agenttel_server.auth.storage")
    async with started_workers(fresh_database_url, 3) as workers:
        await asyncio.gather(*(AuthStorage().initialize(w.db) for w in workers))

        stderr = capsys.readouterr().err
        assert stderr.count(BANNER) == 1
        password = re.search(r"password: (\S+)", stderr).group(1)
        assert len(password) >= 16
        assert password not in caplog.text  # never in the structured log

        rows = await _fetch(workers[0], "SELECT username, password_hash, role FROM users")
        assert len(rows) == 1
        username, password_hash, role = rows[0]
        assert (username, role) == ("admin", "admin")
        assert JWTManager.verify_password(password, password_hash)

        # A restart with the user already there creates nothing and shows nothing.
        await AuthStorage().initialize(workers[1].db)
        assert BANNER not in capsys.readouterr().err
        assert len(await _fetch(workers[0], "SELECT id FROM users")) == 1


async def test_configured_admin_password_is_used_without_a_banner(fresh_database_url, monkeypatch, caplog, capsys):
    monkeypatch.setattr(settings, "default_admin_password", "operator-chosen-password")
    caplog.set_level(logging.INFO, logger="agenttel_server.auth.storage")
    async with started_workers(fresh_database_url, 1) as (worker,):
        await AuthStorage().initialize(worker.db)
        rows = await _fetch(worker, "SELECT password_hash FROM users WHERE username = 'admin'")
        assert JWTManager.verify_password("operator-chosen-password", rows[0][0])
        output = capsys.readouterr()
        assert BANNER not in output.err
        assert "operator-chosen-password" not in caplog.text + output.err + output.out


# --- Saved LLM key across the secret change -----------------------------------


async def test_llm_key_saved_under_a_placeholder_secret_is_migrated(fresh_database_url, monkeypatch):
    """An install upgraded from `JWT_SECRET_KEY=change-me-in-production` keeps its LLM key."""
    for name in ("llm_provider", "llm_model", "llm_api_key", "llm_fallback_provider",
                 "llm_background_agents_enabled"):
        monkeypatch.setattr(settings, name, getattr(settings, name))
    async with started_workers(fresh_database_url, 1) as (worker,):
        monkeypatch.setattr(settings, "jwt_secret_key", "change-me-in-production")
        old_ciphertext = LLMSettingsStore._encrypt("sk-test-saved-before-upgrade")
        await worker.db.execute(
            "UPDATE llm_settings SET provider = 'anthropic', api_key_encrypted = $1 WHERE id = 1",
            (old_ciphertext,),
        )
        await worker.db.commit()

        monkeypatch.setattr(settings, "jwt_secret_key", "")
        await ensure_jwt_secret(worker.db)
        assert await LLMSettingsStore().load_from_db(worker.db) is True
        assert settings.llm_api_key == "sk-test-saved-before-upgrade"

        (stored,) = (await _fetch(worker, "SELECT api_key_encrypted FROM llm_settings"))[0]
        assert stored != old_ciphertext
        assert LLMSettingsStore._decrypt(stored) == "sk-test-saved-before-upgrade"


async def test_llm_key_under_an_unknown_secret_falls_back_to_env(fresh_database_url, monkeypatch):
    monkeypatch.setattr(settings, "llm_api_key", "sk-from-env")
    async with started_workers(fresh_database_url, 1) as (worker,):
        monkeypatch.setattr(settings, "jwt_secret_key", "a-secret-that-was-later-replaced")
        await worker.db.execute(
            "UPDATE llm_settings SET api_key_encrypted = $1 WHERE id = 1",
            (LLMSettingsStore._encrypt("sk-lost"),),
        )
        await worker.db.commit()

        monkeypatch.setattr(settings, "jwt_secret_key", "the-current-secret-0123456789abcdef")
        assert await LLMSettingsStore().load_from_db(worker.db) is False
        assert settings.llm_api_key == "sk-from-env"
