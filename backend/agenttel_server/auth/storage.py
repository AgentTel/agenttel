"""Auth-specific storage for users and API keys.

Uses its own tables (users, api_keys) on the shared database connection
managed by the main Storage class.  Works with AsyncpgPoolWrapper (PostgreSQL).
"""

from __future__ import annotations

import logging
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from ulid import ULID

from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import (
    MAX_PASSWORD_BYTES,
    ROLE_RANK,
    APIKeyCreate,
    APIKeyResponse,
    Role,
    UserCreate,
    UserResponse,
)
from agenttel_server.platform.storage.postgres import USERS_LOCK_KEY

logger = logging.getLogger(__name__)


class EmailTakenError(ValueError):
    """Another user has the email, or has it as their username, ignoring capitals."""


class UsernameTakenError(ValueError):
    """Another user has the username, or has it as their email ignoring capitals."""


class TeamNameTakenError(ValueError):
    """Another team has the slug a new team would get."""


@dataclass(frozen=True)
class NewTeam:
    """A team (tenant) made together with its first user, whose tenant_id is its id."""

    name: str
    slug: str


# What a unique constraint that fires anyway means. The checks run under a lock only user
# creation takes, so a team added another way, or a row added by hand, can still beat them.
_TAKEN_BY_CONSTRAINT: dict[str, type[ValueError]] = {
    "users_email_key": EmailTakenError,
    "uq_users_email_lower": EmailTakenError,
    "users_username_key": UsernameTakenError,
    "tenants_slug_key": TeamNameTakenError,
}


async def _found(db: Any, sql: str, params: tuple[Any, ...]) -> bool:
    async with db.execute(sql, params) as cur:
        return await cur.fetchone() is not None


def _get_tenant_id(row: object) -> str:
    """Safely extract tenant_id from a database row, falling back to 'default'.

    Works with both asyncpg Record and dict-like objects.
    """
    try:
        val = row["tenant_id"]  # type: ignore[index]
        return val if val is not None else "default"
    except (KeyError, IndexError):
        return "default"


def _token_version(row: Any) -> int:
    """users.token_version, 0 for a row read before the column was there."""
    try:
        return int(row["token_version"] or 0)
    except (KeyError, IndexError, TypeError, ValueError):
        return 0


def _user_from_row(row: Any) -> UserResponse:
    return UserResponse(
        id=row["id"],
        username=row["username"],
        email=row["email"],
        role=Role(row["role"]),
        tenant_id=_get_tenant_id(row),
        created_at=row["created_at"],
        is_active=bool(row["is_active"]),
        token_version=_token_version(row),
    )


class AuthStorage:
    """Auth-specific storage for users and API keys."""

    def __init__(self, db: Any = None) -> None:
        """``db`` given: use it as is (admin commands); the app calls initialize()."""
        self._db: Any = db

    @property
    def db(self) -> Any:
        if self._db is None:
            raise RuntimeError("Storage not initialized -- call initialize() first")
        return self._db

    async def initialize(self, db_connection: Any) -> None:
        """Initialize using the database connection from main storage.

        The users and api_keys tables are already created by the
        PostgreSQL schema in postgres.py.
        """
        self._db = db_connection
        await self._ensure_default_admin()
        logger.info("AuthStorage initialized")

    async def _ensure_default_admin(self) -> None:
        """Create the first admin on first run (no users yet).

        DEFAULT_ADMIN_PASSWORD set → that password. Unset → a generated one,
        logged once in a banner. Workers starting together may all get here;
        the insert is ON CONFLICT DO NOTHING and only the worker whose insert
        created the user logs the password.
        """
        from agenttel_server.config import settings
        from agenttel_server.platform.secrets_bootstrap import generate_password

        async with self.db.execute("SELECT COUNT(*) FROM users") as cur:
            row = await cur.fetchone()
            if row and row[0] > 0:
                return

        generated = not settings.default_admin_password
        password = generate_password() if generated else settings.default_admin_password
        password_hash = await JWTManager.hash_password_in_thread(password)
        now = datetime.now(timezone.utc).isoformat()
        async with self.db.execute(
            "INSERT INTO users (id, username, email, password_hash, role, tenant_id, is_active, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING RETURNING id",
            (str(ULID()), "admin", "admin@localhost", password_hash,
             Role.ADMIN.value, "default", 1, now),
        ) as cur:
            created = await cur.fetchone()
        await self.db.commit()
        if created is None:
            logger.info("Default admin user already exists (created by another worker)")
            return
        if generated:
            # Plain text on stderr, not the JSON log: `docker compose logs backend`
            # shows it framed, and the password stays out of structured log pipelines.
            rule = "=" * 64
            print(
                f"\n{rule}\nAgentTel first start: created the admin account.\n"
                f"  username: admin\n  password: {password}\n"
                "This password is shown once. Lost it? Get a new one with\n"
                "  docker compose exec backend agenttel reset-password admin\n"
                "To choose your own instead, set DEFAULT_ADMIN_PASSWORD before the\n"
                f"first start.\n{rule}\n",
                file=sys.stderr, flush=True,
            )
            logger.warning("Created the admin account; its generated password is printed once above, in the plain-text output")
        else:
            logger.info("Default admin user created with DEFAULT_ADMIN_PASSWORD (id=%s)", created[0])

    # ------------------------------------------------------------------
    # Users
    # ------------------------------------------------------------------

    async def create_user(self, user: UserCreate, *, team: NewTeam | None = None) -> UserResponse:
        """Create a user, and with ``team`` the team they're the first of, in one transaction.

        Refuses, in this order: EmailTakenError when another user has the email, ignoring
        capitals; TeamNameTakenError when another team has ``team``'s slug; UsernameTakenError
        when another user has the username. Each is a ValueError. User creations take turns, so
        two at once can't both pass the checks, and a refusal leaves nothing behind (no team
        without its admin).

        Sign-in takes a username or an email, so neither may be another user's other one either:
        an email that is someone's username, or a username that is someone's email (both ignoring
        capitals), would let that user's sign-in shadow this one's.
        """
        password_hash = await JWTManager.hash_password_in_thread(user.password)  # before the lock: it's the slow part
        now = datetime.now(timezone.utc).isoformat()
        user_id = str(ULID())

        try:
            async with self.db.transaction() as tx:
                await tx.execute("SELECT pg_advisory_xact_lock(?)", (USERS_LOCK_KEY,))
                if await _found(
                    tx, "SELECT 1 FROM users WHERE lower(email) = lower(?) OR lower(username) = lower(?) LIMIT 1",
                    (user.email, user.email),
                ):
                    raise EmailTakenError("Another user has that email")
                if team is not None and await _found(tx, "SELECT 1 FROM tenants WHERE slug = ? LIMIT 1", (team.slug,)):
                    raise TeamNameTakenError("Another team has that slug")
                if await _found(
                    tx, "SELECT 1 FROM users WHERE username = ? OR lower(email) = lower(?) LIMIT 1",
                    (user.username, user.username),
                ):
                    raise UsernameTakenError("Another user has that username")
                if team is not None:
                    await tx.execute(
                        "INSERT INTO tenants (id, name, slug, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                        (user.tenant_id, team.name, team.slug, now, now),
                    )
                await tx.execute(
                    "INSERT INTO users (id, username, email, password_hash, role, tenant_id, is_active, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (user_id, user.username, user.email, password_hash, user.role.value, user.tenant_id, 1, now),
                )
        except (EmailTakenError, TeamNameTakenError, UsernameTakenError):
            raise
        except Exception as exc:
            # A constraint asyncpg reports: IntegrityError, UniqueViolationError and the like
            exc_name = type(exc).__name__
            if "Integrity" in exc_name or "Unique" in exc_name or "Violation" in exc_name:
                taken = _TAKEN_BY_CONSTRAINT.get(getattr(exc, "constraint_name", None) or "", ValueError)
                raise taken(f"Already taken: {exc}") from exc
            raise

        return UserResponse(
            id=user_id,
            username=user.username,
            email=user.email,
            role=user.role,
            tenant_id=user.tenant_id,
            created_at=now,
            is_active=True,
        )

    async def get_user_by_id(self, user_id: str) -> UserResponse | None:
        """Look up a user by their ID."""
        async with self.db.execute("SELECT * FROM users WHERE id = ?", (user_id,)) as cur:
            row = await cur.fetchone()
            return None if row is None else _user_from_row(row)

    async def get_user_by_username(self, username: str) -> tuple[UserResponse, str] | None:
        """Returns (user, password_hash) tuple, or None."""
        async with self.db.execute(
            "SELECT * FROM users WHERE username = ?", (username,)
        ) as cur:
            row = await cur.fetchone()
            if row is None:
                return None
            return _user_from_row(row), row["password_hash"]

    async def get_user_signing_in(self, name: str) -> tuple[UserResponse, str] | None:
        """(user, password_hash) for who ``name`` signs in as, or None.

        The user whose username is ``name``; else the one whose email it is, ignoring capitals
        and the spaces around it. A username always wins. None when nobody matches, or when two
        users have the email under different capitals (a database that had such a pair before
        emails were unique that way): never a guess. One query either way, so the time taken
        doesn't tell a username from anything else.
        """
        async with self.db.execute(
            "SELECT * FROM users WHERE username = ? OR lower(email) = lower(?) "
            "ORDER BY username = ? DESC LIMIT 2",
            (name, name.strip(), name),
        ) as cur:
            rows = await cur.fetchall()
        # The username's row comes first. Without one, every row matched by email
        if rows and (rows[0]["username"] == name or len(rows) == 1):
            return _user_from_row(rows[0]), rows[0]["password_hash"]
        return None

    async def list_users(self, tenant_id: str | None = None) -> list[UserResponse]:
        """List one tenant's users, or every user when ``tenant_id`` is None (platform admin)."""
        if tenant_id is None:
            query, params = "SELECT * FROM users ORDER BY created_at", ()
        else:
            query, params = "SELECT * FROM users WHERE tenant_id = ? ORDER BY created_at", (tenant_id,)
        async with self.db.execute(query, params) as cur:
            rows = await cur.fetchall()
            return [_user_from_row(row) for row in rows]

    async def update_user_role(self, user_id: str, role: Role) -> bool:
        """Update a user's role. Returns True if the user was found and updated."""
        cursor = await self.db.execute(
            "UPDATE users SET role = ? WHERE id = ?", (role.value, user_id)
        )
        await self.db.commit()
        return cursor.rowcount > 0

    async def deactivate_user(self, user_id: str, tenant_id: str) -> bool:
        """Deactivate a user of ``tenant_id``. True if found and deactivated."""
        cursor = await self.db.execute(
            "UPDATE users SET is_active = 0 WHERE id = ? AND tenant_id = ?", (user_id, tenant_id)
        )
        await self.db.commit()
        return cursor.rowcount > 0

    async def set_password(self, user_id: str, password: str) -> int | None:
        """Replace a user's password and end every sign-in made before: their token version goes up, so
        the login tokens signed with the old one are refused. API keys stay.

        Returns the version this change set, read in the same statement, so a token minted from it ends
        with any change made after; None if there's no such user."""
        password_hash = await JWTManager.hash_password_in_thread(password)
        async with self.db.execute(
            "UPDATE users SET password_hash = ?, token_version = token_version + 1 WHERE id = ? "
            "RETURNING token_version",
            (password_hash, user_id),
        ) as cur:
            row = await cur.fetchone()
        await self.db.commit()
        return None if row is None else int(row[0])

    async def upgrade_password_hash(self, user_id: str, old_hash: str, password: str) -> bool:
        """Replace a hash from before bcrypt with a bcrypt one of the same password, once it has just
        matched. Only the hash changes, so no sign-in ends; and only while it is still ``old_hash``, so a
        password changed meanwhile stays. True if it was replaced.

        A password over MAX_PASSWORD_BYTES keeps its old hash: bcrypt reads no more than that and
        refuses the rest, and the old hash still checks it. Its owner's next change of password moves
        it to bcrypt, as a new password can't be that long."""
        if len(password.encode("utf-8")) > MAX_PASSWORD_BYTES:
            return False
        new_hash = await JWTManager.hash_password_in_thread(password)
        cursor = await self.db.execute(
            "UPDATE users SET password_hash = ? WHERE id = ? AND password_hash = ?",
            (new_hash, user_id, old_hash),
        )
        await self.db.commit()
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # API Keys
    # ------------------------------------------------------------------

    async def create_api_key(
        self, user_id: str, key: APIKeyCreate
    ) -> tuple[APIKeyResponse, str]:
        """Create an API key. Returns (key_response, raw_key).

        The raw key is only returned once at creation time.
        """
        raw_key = JWTManager.generate_api_key()
        key_hash = JWTManager.hash_api_key(raw_key)
        key_prefix = raw_key[:8]
        now = datetime.now(timezone.utc).isoformat()
        key_id = str(ULID())

        await self.db.execute(
            "INSERT INTO api_keys (id, name, key_hash, key_prefix, user_id, role, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (key_id, key.name, key_hash, key_prefix, user_id, key.role.value, now),
        )
        await self.db.commit()

        response = APIKeyResponse(
            id=key_id,
            name=key.name,
            key_prefix=key_prefix,
            role=key.role,
            created_at=now,
        )
        return response, raw_key

    async def get_user_by_api_key_hash(self, key_hash: str) -> UserResponse | None:
        """Look up a user by API key hash. Also updates last_used timestamp."""
        async with self.db.execute(
            "SELECT ak.user_id, ak.role as key_role, u.* FROM api_keys ak "
            "JOIN users u ON ak.user_id = u.id "
            "WHERE ak.key_hash = ?",
            (key_hash,),
        ) as cur:
            row = await cur.fetchone()
            if row is None:
                return None

            # Update last_used timestamp
            now = datetime.now(timezone.utc).isoformat()
            await self.db.execute(
                "UPDATE api_keys SET last_used = ? WHERE key_hash = ?",
                (now, key_hash),
            )
            await self.db.commit()

            # The key's role, but never more than the user's current role:
            # a key can't outrank its owner, even after the owner is demoted.
            key_role, user_role = Role(row["key_role"]), Role(row["role"])
            return UserResponse(
                id=row["id"],
                username=row["username"],
                email=row["email"],
                role=min(key_role, user_role, key=ROLE_RANK.__getitem__),
                tenant_id=_get_tenant_id(row),
                created_at=row["created_at"],
                is_active=bool(row["is_active"]),
                token_version=_token_version(row),
            )

    async def list_api_keys(self, user_id: str) -> list[APIKeyResponse]:
        """List all API keys for a user."""
        async with self.db.execute(
            "SELECT * FROM api_keys WHERE user_id = ? ORDER BY created_at", (user_id,)
        ) as cur:
            rows = await cur.fetchall()
            return [
                APIKeyResponse(
                    id=row["id"],
                    name=row["name"],
                    key_prefix=row["key_prefix"],
                    role=Role(row["role"]),
                    created_at=row["created_at"],
                    last_used=row["last_used"],
                )
                for row in rows
            ]

    async def delete_api_key(self, key_id: str) -> bool:
        """Delete an API key. Returns True if the key was found and deleted."""
        cursor = await self.db.execute("DELETE FROM api_keys WHERE id = ?", (key_id,))
        await self.db.commit()
        return cursor.rowcount > 0


# Module-level singleton
auth_storage = AuthStorage()
