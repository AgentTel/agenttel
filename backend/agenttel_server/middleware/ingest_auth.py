"""Ingestion API key authentication middleware.

Validates the ``X-AgentTel-API-Key`` header against hashed keys stored in
the ``ingest_keys`` table.  Used as a FastAPI dependency on OTLP ingestion
endpoints that require authentication.

Keys are required by default. Only with ``AUTH_ENABLED=false`` do the
ingestion endpoints accept requests without an API key, scoped to the
``"default"`` tenant.

Includes per-key rate limiting via an in-memory token bucket.

Lookups go through a per-process cache:

    key hash ──▶ cache hit (known 60 s, unknown 10 s) ──▶ row or 401
             └─▶ miss ──▶ this client over its failed lookups? ──▶ 429 + Retry-After
                       └─▶ Postgres ──▶ cached ──▶ row, or 401 (a failed lookup for the client)
                               └─ error ──▶ 503 + Retry-After (never 401: exporters drop data on 401)

Successful traffic is limited per key; failed lookups per client, checked
after the cache, so a flood of random keys costs no Postgres lookups. The
client is the address the request came from, or behind a proxy listed in
TRUSTED_PROXIES the one that proxy saw (middleware/client_address.py; compose
lists the bundled nginx). Behind a proxy not listed, all clients share its
address, so while it's throttled a key that worked here before keeps working
from its expired entry instead of getting 429. Unknown keys have their own
LRU, so a flood can't evict the real keys' entries.

A revoked key stops working within 60 s (at once in the process that revoked it). A key whose tenant is
suspended gets 403; when whether it is can't be read, and no earlier answer is cached, 503 + Retry-After.

After the lookup (platform/ingest_keys.py, platform/ingest_rejections.py):

    key accepted ──▶ last_used_at, written at most once a minute per key
    no such key, or revoked ──▶ counted with its first 8 characters, for the
                                first-run screen (never the whole key)
"""

from __future__ import annotations

import logging
import math
import time
from collections import OrderedDict

from fastapi import Header, HTTPException, Request
from pydantic import BaseModel

from agenttel_server.config import settings
from agenttel_server.middleware.client_address import client_address
from agenttel_server.platform import prometheus, tenant_status
from agenttel_server.platform.context import set_tenant_id
from agenttel_server.platform.ingest_keys import hash_ingest_key, key_is_revoked, note_key_used
from agenttel_server.platform.ingest_rejections import rejected_keys

INGEST_KEY_HEADER = "X-AgentTel-API-Key"

logger = logging.getLogger(__name__)


class IngestionContext(BaseModel):
    """Typed result from API key verification."""

    key_id: str
    tenant_id: str = "default"
    name: str
    client_name: str
    environment: str
    rate_limit_rpm: int
    # The key still has a kept copy to show (the first-app key): its first spans discard it.
    reveal_pending: bool = False


KEY_CACHE_TTL_SEC = 60.0
UNKNOWN_KEY_CACHE_TTL_SEC = 10.0
KEY_CACHE_SIZE = 10_000  # per kind: known keys and unknown keys each
STORE_RETRY_AFTER_SEC = "5"
FAILED_LOOKUPS_PER_MINUTE = 60  # per client (middleware/client_address.py)
FAILED_LOOKUP_IPS = 10_000

_MISS = object()


class _TtlLru:
    def __init__(self) -> None:
        self.entries: OrderedDict[str, tuple[float, dict | None]] = OrderedDict()

    def get(self, key: str) -> object:
        entry = self.entries.get(key)
        if entry is None or entry[0] <= time.monotonic():
            return _MISS
        return entry[1]

    def get_expired(self, key: str) -> object:
        """The entry even after its TTL (until evicted), or ``_MISS``."""
        entry = self.entries.get(key)
        return _MISS if entry is None else entry[1]

    def put(self, key: str, value: dict | None, ttl: float) -> None:
        self.entries[key] = (time.monotonic() + ttl, value)
        self.entries.move_to_end(key)
        while len(self.entries) > KEY_CACHE_SIZE:
            self.entries.popitem(last=False)


class IngestKeyCache:
    """Key hash → ``ingest_keys`` row, or None for a key that doesn't exist."""

    def __init__(self) -> None:
        self._known = _TtlLru()
        self._unknown = _TtlLru()

    def get(self, key_hash: str) -> object:
        """The cached row (None for an unknown key), or ``_MISS``."""
        row = self._known.get(key_hash)
        return row if row is not _MISS else self._unknown.get(key_hash)

    def last_known(self, key_hash: str) -> dict | None:
        """A key's last good row, even past its TTL; None when it was never known here."""
        row = self._known.get_expired(key_hash)
        return None if row is _MISS else row  # type: ignore[return-value]

    def put(self, key_hash: str, row: dict | None) -> None:
        if row is None:
            self._unknown.put(key_hash, None, UNKNOWN_KEY_CACHE_TTL_SEC)
        else:
            self._unknown.entries.pop(key_hash, None)
            self._known.put(key_hash, row, KEY_CACHE_TTL_SEC)

    def clear(self) -> None:
        self._known.entries.clear()
        self._unknown.entries.clear()


ingest_key_cache = IngestKeyCache()


class FailedLookupLimiter:
    """Failed key lookups per client address, in one-minute windows."""

    def __init__(self) -> None:
        self._windows: OrderedDict[str, tuple[float, int]] = OrderedDict()  # ip -> (window start, failures)

    def retry_after(self, client_ip: str) -> int | None:
        """Seconds until ``client_ip`` may try unknown keys again, or None when it may now."""
        window = self._windows.get(client_ip)
        if window is None:
            return None
        elapsed = time.monotonic() - window[0]
        if elapsed >= 60 or window[1] < FAILED_LOOKUPS_PER_MINUTE:
            return None
        return max(1, math.ceil(60 - elapsed))

    def record(self, client_ip: str) -> None:
        now = time.monotonic()
        start, failures = self._windows.get(client_ip, (now, 0))
        if now - start >= 60:
            start, failures = now, 0
        self._windows[client_ip] = (start, failures + 1)
        self._windows.move_to_end(client_ip)
        while len(self._windows) > FAILED_LOOKUP_IPS:
            self._windows.popitem(last=False)

    def clear(self) -> None:
        self._windows.clear()


failed_lookups = FailedLookupLimiter()


async def _lookup_key(key_hash: str, client_ip: str) -> dict | None:
    cached = ingest_key_cache.get(key_hash)
    if cached is not _MISS:
        prometheus.INGEST_KEY_LOOKUPS.labels("cached").inc()
        return cached  # type: ignore[return-value]

    wait = failed_lookups.retry_after(client_ip)
    if wait is not None:
        # Behind a proxy not trusted, every client shares its address: while a flood throttles it, keys
        # that worked here recently keep working (their revocation waits for the flood).
        last_known = ingest_key_cache.last_known(key_hash)
        if last_known is not None:
            prometheus.INGEST_KEY_LOOKUPS.labels("last_known").inc()
            return last_known
        prometheus.INGEST_KEY_LOOKUPS.labels("throttled").inc()
        raise HTTPException(
            status_code=429,
            detail="Too many requests with unknown ingest keys",
            headers={"Retry-After": str(wait)},
        )

    from agenttel_server.data.storage import storage

    try:
        row = await storage.get_ingest_key_by_hash(key_hash)
    except Exception as exc:
        prometheus.INGEST_KEY_LOOKUPS.labels("error").inc()
        logger.exception("Failed to look up ingest API key")
        raise HTTPException(
            status_code=503,
            detail="Ingest key lookup unavailable; try again shortly",
            headers={"Retry-After": STORE_RETRY_AFTER_SEC},
        ) from exc
    prometheus.INGEST_KEY_LOOKUPS.labels("database").inc()
    ingest_key_cache.put(key_hash, row)
    if row is None or key_is_revoked(row):
        failed_lookups.record(client_ip)
    return row


# --- Per-key rate limiting (in-memory token bucket) ---

_rate_buckets: dict[str, tuple[float, int]] = {}  # key_id -> (last_refill_ts, tokens)


def _check_key_rate_limit(key_id: str, limit_rpm: int) -> bool:
    """Token-bucket rate check. Returns True if request is allowed."""
    if limit_rpm <= 0:
        return True

    now = time.monotonic()
    last_refill, tokens = _rate_buckets.get(key_id, (now, limit_rpm))

    # Refill tokens based on elapsed time
    elapsed = now - last_refill
    refill = int(elapsed * limit_rpm / 60)
    if refill > 0:
        tokens = min(tokens + refill, limit_rpm)
        last_refill = now

    if tokens > 0:
        _rate_buckets[key_id] = (last_refill, tokens - 1)
        return True

    _rate_buckets[key_id] = (last_refill, tokens)
    return False


async def verify_ingest_api_key(
    x_agenttel_api_key: str | None = Header(None, alias=INGEST_KEY_HEADER),
    request: Request = None,  # type: ignore[assignment]  # FastAPI injects it
) -> IngestionContext:
    """FastAPI dependency: validate X-AgentTel-API-Key header.

    When ``settings.auth_enabled`` is ``False``, requests without the
    header are accepted and scoped to the ``"default"`` tenant.

    Returns an ``IngestionContext`` with key metadata if valid. An ingest route checks the key
    before it reads the body (api/otlp_codec.OtlpRoute) and keeps what it found on the request,
    which the route's own dependency then returns: the key is checked and counted once.
    """
    found = getattr(request.state, "ingest_context", None) if request is not None else None
    if isinstance(found, IngestionContext):
        return found
    # Bypass auth when disabled (development mode)
    if not settings.auth_enabled:
        # If a tenant_id is already set by upstream middleware
        # (TenantContextMiddleware reads X-Test-Tenant when auth is
        # disabled), respect it. Otherwise default to "default".
        from agenttel_server.platform.context import _tenant_id_var
        existing = _tenant_id_var.get()
        tenant_id = existing if existing else "default"
        if not existing:
            set_tenant_id(tenant_id)
        return IngestionContext(
            key_id="anonymous",
            tenant_id=tenant_id,
            name="anonymous",
            client_name="",
            environment="",
            rate_limit_rpm=0,
        )

    # Auth enabled — header is required
    if not x_agenttel_api_key:
        raise HTTPException(status_code=401, detail="X-AgentTel-API-Key header required")

    client_ip = await client_address(request) if request is not None else "unknown"
    row = await _lookup_key(hash_ingest_key(x_agenttel_api_key), client_ip)

    if row is None:
        await rejected_keys.record(x_agenttel_api_key)
        raise HTTPException(status_code=401, detail="Invalid or revoked API key")

    if key_is_revoked(row):
        await rejected_keys.record(x_agenttel_api_key)
        raise HTTPException(status_code=401, detail="API key has been revoked")

    # Per-key rate limiting
    rate_limit = row.get("rate_limit_rpm", 10000)
    if not _check_key_rate_limit(row["id"], rate_limit):
        # One token refills every 60 / limit seconds.
        retry_after = str(max(1, math.ceil(60 / rate_limit)))
        raise HTTPException(status_code=429, detail="Key rate limit exceeded", headers={"Retry-After": retry_after})

    tenant_id = row.get("tenant_id", "default")
    try:
        suspended = await tenant_status.is_suspended(tenant_id)
    except Exception as exc:  # the store's failure, not the sender's: exporters retry a 503, not a 500
        logger.exception("Failed to read whether tenant %s is suspended", tenant_id)
        raise HTTPException(
            status_code=503,
            detail="Ingest key lookup unavailable; try again shortly",
            headers={"Retry-After": STORE_RETRY_AFTER_SEC},
        ) from exc
    if suspended:
        raise HTTPException(status_code=403, detail="This key's tenant is suspended")
    set_tenant_id(tenant_id)
    await note_key_used(row["id"])

    return IngestionContext(
        key_id=row["id"],
        tenant_id=tenant_id,
        name=row.get("name", ""),
        client_name=row.get("client_name", ""),
        environment=row.get("environment", ""),
        rate_limit_rpm=rate_limit,
        reveal_pending=bool(row.get("reveal_pending")),
    )
