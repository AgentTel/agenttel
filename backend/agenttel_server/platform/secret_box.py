"""Encryption at rest for secrets the server keeps in Postgres.

    JWT_SECRET_KEY ──HKDF-SHA256 (salt, info per purpose)──▶ Fernet key ──▶ ciphertext

One derived key per purpose, so a ciphertext stored for one purpose never
decrypts as another. Fernet authenticates as well as encrypts: a changed or
foreign ciphertext raises ``InvalidToken`` instead of decrypting to garbage.
Changing JWT_SECRET_KEY makes every stored ciphertext unreadable.
"""

from __future__ import annotations

import base64
from typing import NamedTuple

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from agenttel_server.config import settings

__all__ = [
    "INGEST_KEY_REVEAL", "LLM_API_KEY", "MCP_CALL_ARGUMENTS", "InvalidToken", "SecretPurpose", "decrypt", "encrypt",
    "fernet",
]


class SecretPurpose(NamedTuple):
    """The HKDF salt and info a purpose's key is derived with. Never change a published one."""

    salt: bytes
    info: bytes


# The LLM API key in llm_settings (platform/llm/settings_store.py).
LLM_API_KEY = SecretPurpose(b"agenttel-llm-settings", b"llm-api-key-encryption")
# An ingest key kept for showing again until its first span (platform/ingest_keys.py).
INGEST_KEY_REVEAL = SecretPurpose(b"agenttel-ingest-keys", b"ingest-key-reveal")
# The arguments of an external MCP tool's call held for a person's approval (mcp/external_agent.py).
MCP_CALL_ARGUMENTS = SecretPurpose(b"agenttel-mcp-calls", b"mcp-call-arguments")


def fernet(purpose: SecretPurpose, secret: str | None = None) -> Fernet:
    """The Fernet for ``purpose``, keyed from JWT_SECRET_KEY (or ``secret``)."""
    key_material = (settings.jwt_secret_key if secret is None else secret).encode("utf-8")
    derived = HKDF(algorithm=SHA256(), length=32, salt=purpose.salt, info=purpose.info).derive(key_material)
    return Fernet(base64.urlsafe_b64encode(derived))


def encrypt(purpose: SecretPurpose, plaintext: str) -> str:
    """``plaintext`` encrypted for ``purpose``, as base64 text."""
    return fernet(purpose).encrypt(plaintext.encode("utf-8")).decode("utf-8")


def decrypt(purpose: SecretPurpose, ciphertext: str) -> str:
    """The plaintext of ``ciphertext``; raises ``InvalidToken`` when it wasn't made for ``purpose``."""
    return fernet(purpose).decrypt(ciphertext.encode("utf-8")).decode("utf-8")
