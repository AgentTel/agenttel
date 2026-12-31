"""JWT token management and password hashing utilities."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import bcrypt
import jwt

from agenttel_server.auth.models import MAX_PASSWORD_BYTES

# What verify_token raises for any token it refuses: PyJWT's base error, so a bad key is caught along with a
# bad token. Callers import it from here, never from the JWT library.
JWTError = jwt.PyJWTError

# Where the server runs bcrypt: each hash or check is a quarter of a second or more of work, which on the event
# loop would hold up every other request. bcrypt lets go of the GIL, so a thread is enough. They're threads of its
# own because the default executor also runs every to_thread in the app and its DNS lookups, which a flood of
# sign-ins would hold up. Four, because it's all CPU: more would take the cores from the rest of the server.
# Their queue has no end of its own: a route that uses them takes a ``password_turn`` first (auth/dependencies.py).
_PASSWORD_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="password")


class JWTManager:
    """Handles JWT creation/verification, password hashing, and API key generation."""

    def __init__(
        self,
        secret_key: str,
        algorithm: str = "HS256",
        access_token_expire_minutes: int = 60,
    ):
        if algorithm.lower() == "none":
            raise ValueError("A login token has to be signed: the 'none' algorithm isn't allowed")
        self._secret = secret_key
        self._algorithm = algorithm
        self._expire_minutes = access_token_expire_minutes

    def create_access_token(
        self, user_id: str, username: str, role: str, tenant_id: str = "default", token_version: int = 0,
    ) -> str:
        """Create a JWT access token. ``ver`` is the user's token version (users.token_version): a token
        with another is refused, so raising it ends every sign-in made before."""
        now = datetime.now(timezone.utc)
        expire = now + timedelta(minutes=self._expire_minutes)
        payload = {
            "sub": user_id,
            "username": username,
            "role": role,
            "tid": tenant_id,
            "ver": token_version,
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
        """Verify and decode a JWT token. Raises JWTError on failure.

        Only this manager's algorithm is accepted, whatever the token's header names, so neither ``none`` nor
        another algorithm gets through.
        """
        # PyJWT refuses a token whose ``iat`` is later than now, which python-jose (the library before it) never
        # did, so a token signed on a server whose clock runs a second ahead of this one's would be refused: that
        # check is off, and ``iat`` only has to be a whole number, as before. The signature, ``exp`` and ``nbf``
        # are checked with no leeway. The options are a new dict on every call, so no call can change another's.
        payload = jwt.decode(token, self._secret, algorithms=[self._algorithm], options={"verify_iat": False})
        if "iat" in payload:
            try:
                int(payload["iat"])
            except (TypeError, ValueError, OverflowError):
                raise jwt.InvalidIssuedAtError("Issued At claim (iat) must be an integer.") from None
        return payload

    @staticmethod
    def hash_password(password: str) -> str:
        """Hash password using bcrypt (cost factor 12)."""
        hashed = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=12))
        return hashed.decode("utf-8")

    @staticmethod
    def is_legacy_hash(hashed: str) -> bool:
        """A hash from before bcrypt, replaced at its next sign-in (AuthStorage.upgrade_password_hash)."""
        return not (hashed.startswith("$2b$") or hashed.startswith("$2a$"))

    @staticmethod
    def verify_password(password: str, hashed: str) -> bool:
        """Verify password against stored hash.

        Supports both bcrypt (new) and legacy SHA-256 hashes for migration.
        """
        if hashed.startswith("$2b$") or hashed.startswith("$2a$"):
            # bcrypt refuses more than it reads, and no password that long was ever set.
            encoded = password.encode("utf-8")
            return len(encoded) <= MAX_PASSWORD_BYTES and bcrypt.checkpw(encoded, hashed.encode("utf-8"))
        # Salted SHA-256, from before bcrypt (March 2026): an account that old can still hold one
        if ":" in hashed:
            salt, hash_val = hashed.split(":", 1)
            return hmac.compare_digest(hashlib.sha256(f"{salt}{password}".encode()).hexdigest(), hash_val)
        return False

    @staticmethod
    async def hash_password_in_thread(password: str) -> str:
        """``hash_password`` for async code: the event loop keeps running while it's made."""
        return await asyncio.get_running_loop().run_in_executor(_PASSWORD_POOL, JWTManager.hash_password, password)

    @staticmethod
    async def verify_password_in_thread(password: str, hashed: str) -> bool:
        """``verify_password`` for async code: the event loop keeps running while it's checked."""
        return await asyncio.get_running_loop().run_in_executor(
            _PASSWORD_POOL, JWTManager.verify_password, password, hashed,
        )

    @staticmethod
    def generate_api_key() -> str:
        """Generate a secure API key with recognizable prefix."""
        return f"at_{secrets.token_urlsafe(32)}"

    @staticmethod
    def hash_api_key(key: str) -> str:
        """Hash API key for storage (one-way)."""
        return hashlib.sha256(key.encode()).hexdigest()
