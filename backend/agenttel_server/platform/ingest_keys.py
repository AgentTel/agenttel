"""Ingest keys: the raw ``at_...`` key is shown once; only its SHA-256 hash is stored.

The quickstart key lets the demo traffic generator send telemetry without anyone
creating a key by hand. When QUICKSTART_INGEST_KEY_FILE is set (docker-compose.yml
sets it), every start checks it:

    file holds a live key ──────────────────▶ nothing to do
    no file, or its key was revoked/deleted ─▶ revoke old "quickstart" keys,
                                               create one, write it to the file

Workers starting together run this under one advisory lock, so only one of them
creates the key. The key is for the default tenant.

The first-app key is the one exception to "shown once": the first-run screen
hands it out and must be able to show it again after a reload. So it also keeps
a copy, encrypted (``secret_box.INGEST_KEY_REVEAL``), that admins can read until
the key's first span or 24 hours, whichever comes first:

    POST /api/onboarding/first-app-key ──▶ key + encrypted copy, reveal_until = now + 24 h
    ingest accepts spans on the key ─────▶ copy set to NULL (once per process)
    reveal_until passes ─────────────────▶ copy set to NULL (on the next read, or the
                                           worker's sweep every REVEAL_SWEEP_SEC)
    key revoked or rotated ──────────────▶ copy set to NULL

Ingest also records when it last accepted each key (``last_used_at``), at most
once a minute per key per process.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import secrets
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ulid import ULID

from agenttel_server.models.ingest_key import FirstAppKey
from agenttel_server.platform import secret_box
from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.platform.storage.postgres import QUICKSTART_KEY_LOCK_KEY, advisory_lock

logger = logging.getLogger(__name__)

QUICKSTART_KEY_NAME = "quickstart"
QUICKSTART_TENANT = "default"
QUICKSTART_CLIENT_NAME = "traffic-generator"

FIRST_APP_KEY_NAME = "first-app"
FIRST_APP_RATE_LIMIT_RPM = 10000
REVEAL_FOR = timedelta(hours=24)
REVEAL_SWEEP_SEC = 600
LAST_USED_WRITE_SEC = 60.0
# Per process: keys whose last_used_at or kept copy this process has written.
_KEYS_TRACKED = 10_000


def _utcnow() -> datetime:
    """Now, in UTC (tests move it)."""
    return datetime.now(timezone.utc)


def _monotonic() -> float:
    """A clock for the once-a-minute write (tests move it)."""
    return time.monotonic()


def hash_ingest_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode()).hexdigest()


def new_ingest_key() -> tuple[str, str]:
    """A new raw key and its hash. Store only the hash."""
    raw_key = f"at_{secrets.token_hex(24)}"
    return raw_key, hash_ingest_key(raw_key)


def is_quickstart_key(row: dict) -> bool:
    """The key seeded for the demo traffic generator, not one a person made."""
    return row.get("name") == QUICKSTART_KEY_NAME and row.get("client_name") == QUICKSTART_CLIENT_NAME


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
                key_prefix=raw_key[:12], client_name=QUICKSTART_CLIENT_NAME, environment="demo",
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


# --- The first-app key ------------------------------------------------------------


async def ensure_first_app_key(*, keep_copy: bool) -> tuple[FirstAppKey, bool]:
    """The tenant's first-app key, made now if it has none; True when made now.

    ``keep_copy`` False (a read-only demo) makes it without the encrypted copy, so
    it can never be shown.
    """
    from agenttel_server.data.storage import storage

    raw_key, key_hash = new_ingest_key()
    now = _utcnow()
    created = await storage.add_ingest_key_once(
        key_id=str(ULID()), name=FIRST_APP_KEY_NAME, key_hash=key_hash, key_prefix=raw_key[:12],
        client_name="", environment="", rate_limit_rpm=FIRST_APP_RATE_LIMIT_RPM, created_at=now,
        reveal_ciphertext=secret_box.encrypt(secret_box.INGEST_KEY_REVEAL, raw_key) if keep_copy else None,
        reveal_until=now + REVEAL_FOR if keep_copy else None,
    )
    key = await first_app_key(reveal=keep_copy)
    if key is None:  # revoked between the insert and the read
        raise RuntimeError("the first-app key was revoked while it was being made")
    return key, created


async def first_app_key(*, reveal: bool) -> FirstAppKey | None:
    """The tenant's newest active first-app key; with ``reveal``, its raw value while it may be shown."""
    from agenttel_server.data.storage import storage

    keys = [
        k for k in await storage.list_ingest_keys()
        if k["name"] == FIRST_APP_KEY_NAME and not key_is_revoked(k)
    ]
    if not keys:
        return None
    key = keys[0]  # newest first
    view = FirstAppKey(
        id=key["id"], name=key["name"], key_prefix=key["key_prefix"], last_used_at=key.get("last_used_at"),
    )
    kept = await storage.get_ingest_key_reveal(key["id"])
    if kept is None:
        return view
    ciphertext, until = kept
    if until <= _utcnow():
        await storage.discard_ingest_key_reveal(key["id"])  # 24 hours are up: gone for good
        return view
    if not reveal:
        return view
    try:
        raw_key = secret_box.decrypt(secret_box.INGEST_KEY_REVEAL, ciphertext)
    except secret_box.InvalidToken:
        # JWT_SECRET_KEY changed since: the copy can't be read again, so drop it.
        logger.warning("The first-app key's kept copy no longer decrypts (JWT_SECRET_KEY changed); discarding it")
        await storage.discard_ingest_key_reveal(key["id"])
        return view
    return view.model_copy(update={"raw_key": raw_key, "revealable_until": until.isoformat()})


async def reveal_sweep_loop() -> None:
    """Worker: every REVEAL_SWEEP_SEC, set kept copies whose 24 hours are up to NULL."""
    from agenttel_server.data.storage import storage

    while True:
        await asyncio.sleep(REVEAL_SWEEP_SEC)
        try:
            discarded = await storage.discard_expired_ingest_key_reveals(_utcnow())
        except Exception:
            logger.warning("Expired ingest key copies not discarded; retrying next sweep", exc_info=True)
            continue
        if discarded:
            logger.info("Discarded %d ingest key copies whose 24 hours were up", discarded)


# --- The ingest path --------------------------------------------------------------

_last_used_written: OrderedDict[str, float] = OrderedDict()  # key id -> when this process wrote it
_copies_discarded: OrderedDict[str, None] = OrderedDict()  # key ids whose copy this process discarded


def _remember(cache: OrderedDict, key_id: str, value: object) -> None:
    cache[key_id] = value
    cache.move_to_end(key_id)
    while len(cache) > _KEYS_TRACKED:
        cache.popitem(last=False)


async def note_key_used(key_id: str) -> None:
    """Ingest accepted ``key_id``: write its last_used_at, at most once a minute (per process).

    Never fails the request: a failed write is retried a minute later.
    """
    now = _monotonic()
    written = _last_used_written.get(key_id)
    if written is not None and now - written < LAST_USED_WRITE_SEC:
        return
    _remember(_last_used_written, key_id, now)
    from agenttel_server.data.storage import storage

    try:
        await storage.touch_ingest_key(key_id, _utcnow())
    except Exception:
        logger.warning("last_used_at of ingest key %s not written", key_id, exc_info=True)


async def note_first_span(key_id: str) -> None:
    """Spans arrived on a key with a kept copy: discard the copy for good (once per process).

    The key row in ingest's cache still says a copy is waiting for up to a minute;
    this process's memory of having discarded it keeps that to one UPDATE.
    """
    if key_id in _copies_discarded:
        return
    _remember(_copies_discarded, key_id, None)
    from agenttel_server.data.storage import storage

    try:
        await storage.discard_ingest_key_reveal(key_id)
    except Exception:
        _copies_discarded.pop(key_id, None)  # try again with the next spans
        logger.warning("Kept copy of ingest key %s not discarded; retrying", key_id, exc_info=True)
