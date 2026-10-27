"""Ingest keys: the raw ``at_...`` key is shown once; only its SHA-256 hash is stored.

The quickstart key lets the demo traffic generator send telemetry without anyone
creating a key by hand. When QUICKSTART_INGEST_KEY_FILE is set (docker-compose.yml
sets it), every start checks it:

    file holds a live key ──────────────────▶ nothing to do
    no file, or its key was revoked/deleted ─▶ revoke old "quickstart" keys,
                                               create one, write it to the file

Workers starting together run this under one advisory lock, so only one of them
creates the key. The key is for the default tenant.
"""

from __future__ import annotations

import hashlib
import logging
import os
import secrets
from datetime import datetime, timezone
from pathlib import Path

from ulid import ULID

from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.platform.storage.postgres import QUICKSTART_KEY_LOCK_KEY, advisory_lock

logger = logging.getLogger(__name__)

QUICKSTART_KEY_NAME = "quickstart"
QUICKSTART_TENANT = "default"


def hash_ingest_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode()).hexdigest()


def new_ingest_key() -> tuple[str, str]:
    """A new raw key and its hash. Store only the hash."""
    raw_key = f"at_{secrets.token_hex(24)}"
    return raw_key, hash_ingest_key(raw_key)


def key_is_revoked(row: dict, now: datetime | None = None) -> bool:
    """True once a key's ``revoked_at`` has passed.

    Revoking sets it to now. Rotating sets it to the end of the grace period,
    so the old key keeps working until then. An unreadable value counts as revoked.
    """
    revoked_at = row.get("revoked_at")
    if not revoked_at:
        return False
    try:
        when = datetime.fromisoformat(str(revoked_at))
    except ValueError:
        return True
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when <= (now or datetime.now(timezone.utc))


async def ensure_quickstart_ingest_key(path: str) -> None:
    """Make ``path`` hold a live ingest key for the default tenant."""
    from agenttel_server.data.storage import storage

    caller_tenant = get_tenant_id()
    set_tenant_id(QUICKSTART_TENANT)
    try:
        async with storage.db.pool.acquire() as conn, advisory_lock(conn, QUICKSTART_KEY_LOCK_KEY):
            if await _file_holds_live_key(storage, Path(path)):
                return
            raw_key, key_hash = new_ingest_key()
            # File first: if it can't be written, the database is left as it was.
            _write_key_file(Path(path), raw_key)
            for key in await storage.list_ingest_keys():
                if key["name"] == QUICKSTART_KEY_NAME and not key_is_revoked(key):
                    await storage.revoke_ingest_key(key["id"])
            await storage.save_ingest_key(
                key_id=str(ULID()), name=QUICKSTART_KEY_NAME, key_hash=key_hash,
                key_prefix=raw_key[:12], client_name="traffic-generator", environment="demo",
                rate_limit_rpm=10000, created_at=datetime.now(timezone.utc).isoformat(),
                tenant_id=QUICKSTART_TENANT,
            )
            logger.info("Quickstart ingest key created and written to %s", path)
    except OSError:
        logger.warning("Could not write the quickstart ingest key to %s", path, exc_info=True)
    finally:
        set_tenant_id(caller_tenant)


async def _file_holds_live_key(storage: object, path: Path) -> bool:
    try:
        raw_key = path.read_text().strip()
    except FileNotFoundError:
        return False
    if not raw_key:
        return False
    row = await storage.get_ingest_key_by_hash(hash_ingest_key(raw_key))  # type: ignore[attr-defined]
    return bool(row) and not key_is_revoked(row) and row.get("tenant_id") == QUICKSTART_TENANT


def _write_key_file(path: Path, raw_key: str) -> None:
    """Write atomically. 0644: the traffic generator reads it as another user.

    The file stays inside the agenttel-data volume, and the key can only send
    telemetry, never read anything back.
    """
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(raw_key + "\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
