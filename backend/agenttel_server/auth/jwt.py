"""JWT token management and password hashing utilities."""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone

import bcrypt
from jose import JWTError, jwt  # noqa: F401 — JWTError re-exported for callers

from agenttel_server.auth.models import MAX_PASSWORD_BYTES


class JWTManager:
    """Handles JWT creation/verification, password hashing, and API key generation."""

    def __init__(
        self,
        secret_key: str,
        algorithm: str = "HS256",
        access_token_expire_minutes: int = 60,
    ):
        self._secret = secret_key
        self._algorithm = algorithm
        self._expire_minutes = access_token_expire_minutes

    def create_access_token(
        self, user_id: str, username: str, role: str, tenant_id: str = "default",
    ) -> str:
        """Create a JWT access token."""
        now = datetime.now(timezone.utc)
        expire = now + timedelta(minutes=self._expire_minutes)
        payload = {
            "sub": user_id,
            "username": username,
            "role": role,
            "tid": tenant_id,
            "exp": expire,
            "iat": now,
        }
        return jwt.encode(payload, self._secret, algorithm=self._algorithm)

    def create_expired_token(
        self, user_id: str, username: str, role: str, tenant_id: str = "default",
    ) -> str:
        """Create a JWT token that is already expired. For testing only."""
        now = datetime.now(timezone.utc)
        expire = now - timedelta(minutes=5)
        payload = {
            "sub": user_id,
            "username": username,
            "role": role,
            "tid": tenant_id,
            "exp": expire,
            "iat": now - timedelta(minutes=10),
        }
        return jwt.encode(payload, self._secret, algorithm=self._algorithm)

    def verify_token(self, token: str) -> dict:
        """Verify and decode a JWT token. Raises JWTError on failure."""
        return jwt.decode(token, self._secret, algorithms=[self._algorithm])

    @staticmethod
    def hash_password(password: str) -> str:
        """Hash password using bcrypt (cost factor 12)."""
        hashed = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=12))
        return hashed.decode("utf-8")

    @staticmethod
    def verify_password(password: str, hashed: str) -> bool:
        """Verify password against stored hash.

        Supports both bcrypt (new) and legacy SHA-256 hashes for migration.
        """
        if hashed.startswith("$2b$") or hashed.startswith("$2a$"):
            # bcrypt refuses more than it reads, and no password that long was ever set.
            encoded = password.encode("utf-8")
            return len(encoded) <= MAX_PASSWORD_BYTES and bcrypt.checkpw(encoded, hashed.encode("utf-8"))
        # Legacy SHA-256 fallback — supports existing hashes until migrated
        if ":" in hashed:
            salt, hash_val = hashed.split(":", 1)
            return hashlib.sha256(f"{salt}{password}".encode()).hexdigest() == hash_val
        return False

    @staticmethod
    def generate_api_key() -> str:
        """Generate a secure API key with recognizable prefix."""
        return f"at_{secrets.token_urlsafe(32)}"

    @staticmethod
    def hash_api_key(key: str) -> str:
        """Hash API key for storage (one-way)."""
        return hashlib.sha256(key.encode()).hexdigest()
