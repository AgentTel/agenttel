"""JWT token management and password hashing utilities."""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone

from jose import JWTError, jwt  # noqa: F401 — JWTError re-exported for callers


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
        """Hash password with salt using SHA-256."""
        salt = secrets.token_hex(16)
        hash_val = hashlib.sha256(f"{salt}{password}".encode()).hexdigest()
        return f"{salt}:{hash_val}"

    @staticmethod
    def verify_password(password: str, hashed: str) -> bool:
        """Verify password against stored hash."""
        salt, hash_val = hashed.split(":", 1)
        return hashlib.sha256(f"{salt}{password}".encode()).hexdigest() == hash_val

    @staticmethod
    def generate_api_key() -> str:
        """Generate a secure API key with recognizable prefix."""
        return f"at_{secrets.token_urlsafe(32)}"

    @staticmethod
    def hash_api_key(key: str) -> str:
        """Hash API key for storage (one-way)."""
        return hashlib.sha256(key.encode()).hexdigest()
