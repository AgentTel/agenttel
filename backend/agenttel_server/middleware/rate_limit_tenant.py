"""Request rate limits: a token bucket per tenant, or per client IP.

    request ─▶ ingest path ──────────────────────▶ passes: ingest limits per key (ingest_auth)
            ─▶ a login token this server signed ─▶ its tenant's bucket: tenants.rate_limit_rpm,
            │                                      or TENANT_RATE_LIMIT_RPM when that's null; 0 = none
            │    └─ refused inside the route (401) ─▶ given back to the tenant, taken from the client IP;
            │                                         later requests with that token count per client IP
            └▶ anything else ───────────────────▶ the client IP's bucket, IP_RPM a minute

The client IP is middleware/client_address.py's: X-Forwarded-For believed only from TRUSTED_PROXIES,
so the clients behind the bundled nginx each have their own bucket.

The tenant comes from the token's signed tid claim, not the request's tenant context: the auth
dependencies that set that run inside the route, after this middleware. The claim only decides
which bucket counts the request, never who may do what. A token the auth refuses (its user
deactivated or deleted) never costs the tenant, so a former member can't spend its limit.
A user API key (X-API-Key) counts per client IP, as it needs a database read to find its tenant.
With auth off, every request counts per client IP. Each process keeps its own buckets, and caches
a tenant's own limit for TENANT_LIMIT_TTL_SEC; the admin API drops it at once in the process that
changed it.

Subclasses RateLimitMiddleware so tests find it with isinstance.
"""

from __future__ import annotations

import hashlib
import logging
import time
from collections import OrderedDict

from fastapi.security.utils import get_authorization_scheme_param
from starlette.middleware.base import RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from agenttel_server.auth.dependencies import tenant_of_token
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.middleware.client_address import client_address
from agenttel_server.middleware.load_shedding import INGEST_PATH_PREFIXES
from agenttel_server.middleware.rate_limit import RateLimitMiddleware

logger = logging.getLogger(__name__)

IP_RPM = 600  # a request without a valid login token, per client IP
TENANT_LIMIT_TTL_SEC = 60.0  # a change made in another process applies within this
FAILED_READ_TTL_SEC = 10.0  # after a failed read, the limit it fell back to holds this long
REFUSED_TOKENS_KEPT = 10_000  # each process remembers the latest this many login tokens refused with a 401


class TenantLimits:
    """Tenant id → its own rate_limit_rpm (None: the install's), cached per process.

    A failed read keeps the last value read for that tenant, even past its TTL, and tries again
    after FAILED_READ_TTL_SEC; with nothing read before, the install's limit applies. A read that
    started before ``forget`` or ``clear`` returns what it read but doesn't cache it, so a change
    applies at once in the process that made it.
    """

    def __init__(self) -> None:
        self._cached: dict[str, tuple[float, int | None, bool]] = {}  # tenant -> (read_at, own, failed)
        self._generation: dict[str, int] = {}
        self._epoch = 0

    async def own(self, tenant_id: str) -> int | None:
        cached = self._cached.get(tenant_id)
        if cached is not None:
            read_at, own, failed = cached
            if time.monotonic() - read_at < (FAILED_READ_TTL_SEC if failed else TENANT_LIMIT_TTL_SEC):
                return own
        started = (self._epoch, self._generation.get(tenant_id, 0))
        try:
            tenant = await storage.get_tenant(tenant_id)
        except Exception:
            own, failed = (cached[1] if cached is not None else None), True
            logger.warning(
                "Couldn't read tenant %s's request rate limit; using %s for now", tenant_id,
                "the install's" if own is None else own, exc_info=True,
            )
        else:
            own, failed = (tenant or {}).get("rate_limit_rpm"), False
        if started == (self._epoch, self._generation.get(tenant_id, 0)):
            self._cached[tenant_id] = (time.monotonic(), own, failed)
        return own

    def forget(self, tenant_id: str) -> None:
        """Read the tenant's limit afresh at its next request."""
        self._cached.pop(tenant_id, None)
        self._generation[tenant_id] = self._generation.get(tenant_id, 0) + 1

    def clear(self) -> None:
        self._cached.clear()
        self._epoch += 1


tenant_limits = TenantLimits()


async def tenant_rpm(tenant_id: str) -> int:
    """The tenant's request rate limit a minute: its own, or the install's. 0 = no limit."""
    own = await tenant_limits.own(tenant_id)
    return settings.tenant_rate_limit_rpm if own is None else own


def _bearer_token(request: Request) -> str | None:
    """The request's bearer token, when auth is on: the only time one decides a bucket."""
    if not settings.auth_enabled:
        return None
    scheme, token = get_authorization_scheme_param(request.headers.get("authorization"))
    return token if scheme.lower() == "bearer" and token else None


def _too_many() -> Response:
    return JSONResponse(status_code=429, content={"error": "Rate limit exceeded"})


class TenantRateLimitMiddleware(RateLimitMiddleware):
    """Token-bucket rate limiter keyed by the login token's tenant, or the client IP.

    Parameters
    ----------
    app:
        The ASGI application.
    ip_rpm:
        Requests a minute per client IP, for requests without a valid login token.
    """

    def __init__(self, app: object, ip_rpm: int = IP_RPM) -> None:  # noqa: ANN001
        super().__init__(app, requests_per_minute=ip_rpm)  # type: ignore[arg-type]
        self.ip_rpm = ip_rpm
        # SHA-256 of each login token a route refused (401), oldest first: they count per client IP.
        self._refused: OrderedDict[bytes, None] = OrderedDict()

    def _take(self, key: str, rpm: int) -> bool:
        """Take a token from ``key``'s bucket, which holds a minute's worth; False when it's empty."""
        if rpm <= 0:  # no limit
            return True
        now = time.monotonic()
        tokens, last_refill = self._buckets.get(key, (float(rpm), now))
        # Refill for the time since (capped to the limit, so a lowered one applies at once)
        tokens = min(float(rpm), tokens + (now - last_refill) * rpm / 60.0)
        if tokens < 1.0:
            return False
        self._buckets[key] = (tokens - 1.0, now)
        return True

    def _give_back(self, key: str, rpm: int) -> None:
        """Return the token a request took from ``key``'s bucket."""
        if rpm <= 0 or key not in self._buckets:
            return
        now = time.monotonic()
        tokens, last_refill = self._buckets[key]
        self._buckets[key] = (min(float(rpm), tokens + (now - last_refill) * rpm / 60.0 + 1.0), now)

    def _remember_refused(self, digest: bytes) -> None:
        self._refused[digest] = None
        self._refused.move_to_end(digest)
        while len(self._refused) > REFUSED_TOKENS_KEPT:
            self._refused.popitem(last=False)

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint,
    ) -> Response:
        # Ingest is limited per ingest key once the key is known (ingest_auth), not
        # per client IP here: one collector can front hundreds of services.
        if request.url.path.startswith(INGEST_PATH_PREFIXES):
            return await call_next(request)

        # Behind the bundled nginx every request connects from it: the client is read from its
        # X-Forwarded-For, believed only from TRUSTED_PROXIES.
        ip = await client_address(request)
        token = _bearer_token(request)
        digest = hashlib.sha256(token.encode()).digest() if token else None
        tenant_id = tenant_of_token(token) if token and digest not in self._refused else None
        if tenant_id is None:
            return await call_next(request) if self._take(ip, self.ip_rpm) else _too_many()

        key, rpm = f"tenant:{tenant_id}", await tenant_rpm(tenant_id)
        if not self._take(key, rpm):
            return _too_many()
        response = await call_next(request)
        if response.status_code == 401 and digest is not None:
            # The route refused the login (its user deactivated or deleted): not the tenant's
            # request. It counts against the client IP, as a request without a login does, and so
            # does every later one with this token.
            self._give_back(key, rpm)
            self._take(ip, self.ip_rpm)
            self._remember_refused(digest)
        return response
