"""First-start secrets: no install ever runs with a shared default.

    JWT_SECRET_KEY set ─────────────▶ use it (a known placeholder is refused in config.py)
    unset ──▶ platform_secrets row? ─▶ yes: use the stored one
                                    └▶ no:  generate, store, use

Every worker runs this at startup. The insert is ON CONFLICT DO NOTHING and
everyone then reads the stored row, so all workers sign tokens with the same
secret, and it survives restarts. The LLM API key stored in llm_settings is
encrypted with a key derived from this secret; see
``LLMSettingsStore._decrypt_with_fallback`` for installs upgrading from a
placeholder secret.
"""

from __future__ import annotations

import logging
import secrets
from datetime import datetime, timezone
from typing import Any

from agenttel_server.config import settings

logger = logging.getLogger(__name__)

JWT_SECRET_NAME = "jwt_secret_key"


async def ensure_jwt_secret(db: Any) -> None:
    """Make ``settings.jwt_secret_key`` a real secret, generating one on first start."""
    if settings.jwt_secret_key:
        return
    now = datetime.now(timezone.utc).isoformat()
    await db.execute(
        "INSERT INTO platform_secrets (name, value, created_at) VALUES (?, ?, ?) "
        "ON CONFLICT (name) DO NOTHING",
        (JWT_SECRET_NAME, secrets.token_urlsafe(48), now),
    )
    await db.commit()
    async with db.execute(
        "SELECT value FROM platform_secrets WHERE name = ?", (JWT_SECRET_NAME,),
    ) as cur:
        row = await cur.fetchone()
    settings.jwt_secret_key = row[0]
    logger.info("JWT_SECRET_KEY not set: using the secret generated on first start (stored in the database)")


def generate_password() -> str:
    """A random 20-character password (first admin, new teammates, resets)."""
    return secrets.token_urlsafe(15)[:20]


async def ensure_platform_secret(db: Any, name: str) -> str:
    """The secret stored under ``name``, generated on first use (the same race-safe insert as the JWT secret)."""
    now = datetime.now(timezone.utc).isoformat()
    await db.execute(
        "INSERT INTO platform_secrets (name, value, created_at) VALUES (?, ?, ?) "
        "ON CONFLICT (name) DO NOTHING",
        (name, secrets.token_urlsafe(24), now),
    )
    await db.commit()
    async with db.execute("SELECT value FROM platform_secrets WHERE name = ?", (name,)) as cur:
        row = await cur.fetchone()
    return row[0]
