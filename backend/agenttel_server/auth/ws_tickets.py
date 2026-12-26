"""One-time tickets that open a WebSocket, so no login ever goes in a URL.

A browser can't set a header on a WebSocket, so whatever signs one in rides in its URL, and URLs
are logged (uvicorn's lines, nginx's access log, a proxy's). The web app asks
``POST /api/auth/ws-ticket`` for a ticket, signed in as for any other call, and opens
``/ws/events?ticket=<it>`` straight away:

    issued ────────────────▶ kept as its SHA-256 only, with the user, their tenant and when their login ends
    redeemed ──────────────▶ taken in one step: a second try with it finds nothing
    30 seconds pass ───────▶ gone, redeemed or not
    the store can't answer ▶ an error, never a ticket: the request fails, or the socket is refused

The store is Redis when REDIS_URL is set, so a ticket one worker issues opens a socket on another, and
otherwise this process's memory (one process: dev, tests). It is picked once, as ``create_bus`` picks
the bus, and a Redis that doesn't answer never sends it to memory:

    REDIS_URL set ──────────────────▶ Redis; while it doesn't answer, at startup or later: 503 for a ticket,
                                      4001 for a socket
    REDIS_URL set but unusable ─────▶ memory, with a warning: another worker refuses its tickets
    (no redis package, a URL that can't be parsed)
    no REDIS_URL ───────────────────▶ memory (one process)

Redis needs GETDEL, so 6.2 or later.
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
import time
from collections.abc import Callable
from typing import Any, NamedTuple, Protocol

from agenttel_server.config import settings
from agenttel_server.platform.redis_client import redis_client

logger = logging.getLogger(__name__)

TICKET_TTL_SECONDS = 30
_KEY_PREFIX = "agenttel:ws-ticket:"
# secrets.token_urlsafe(32) is 43 characters: anything far longer is no ticket of ours, and isn't hashed.
_MAX_TICKET_LENGTH = 128


class WsTicket(NamedTuple):
    """Who a ticket opens a socket for. ``login_expires_at`` is the login's own end (the JWT's ``exp``, epoch
    seconds), so the socket ends with it; None only with auth off, where no socket reads a ticket."""

    user_id: str
    tenant_id: str
    login_expires_at: float | None
    token_version: int = 0  # the login's (users.token_version): a password change since ends the socket


class TicketStoreUnavailableError(Exception):
    """The store couldn't answer: no ticket is issued, and none is taken as good."""


class TicketStore(Protocol):
    async def put(self, digest: str, ticket: WsTicket, ttl_seconds: int) -> None: ...

    async def take(self, digest: str) -> WsTicket | None: ...


class MemoryTicketStore:
    """This process's tickets. A check and the removal have no await between them, so a ticket is taken once.

    Every ticket lives as long, so the oldest kept is the first to expire: a put drops expired ones from
    the front and stops at the first that isn't.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._tickets: dict[str, tuple[float, WsTicket]] = {}

    async def put(self, digest: str, ticket: WsTicket, ttl_seconds: int) -> None:
        now = self._clock()
        while self._tickets:
            oldest = next(iter(self._tickets))
            if self._tickets[oldest][0] > now:
                break
            del self._tickets[oldest]
        self._tickets[digest] = (now + ttl_seconds, ticket)

    async def take(self, digest: str) -> WsTicket | None:
        held = self._tickets.pop(digest, None)
        if held is None or self._clock() >= held[0]:
            return None
        return held[1]

    def __len__(self) -> int:
        return len(self._tickets)


class RedisTicketStore:
    """Tickets every worker can redeem: SET with EX, taken with GETDEL (one command, so once).

    ``client`` gives the redis.asyncio client in use, or None once it's gone.
    """

    def __init__(self, client: Callable[[], Any]) -> None:
        self._client = client

    def _redis(self) -> Any:
        client = self._client()
        if client is None:
            raise TicketStoreUnavailableError("Redis is not connected")
        return client

    async def put(self, digest: str, ticket: WsTicket, ttl_seconds: int) -> None:
        client = self._redis()
        try:
            await client.set(_KEY_PREFIX + digest, json.dumps(ticket._asdict()), ex=ttl_seconds)
        except Exception as exc:
            raise TicketStoreUnavailableError("Redis couldn't keep a ticket") from exc

    async def take(self, digest: str) -> WsTicket | None:
        client = self._redis()
        try:
            raw = await client.getdel(_KEY_PREFIX + digest)
        except Exception as exc:
            raise TicketStoreUnavailableError("Redis couldn't give a ticket back") from exc
        if raw is None:
            return None
        held = json.loads(raw)
        return WsTicket(held["user_id"], held["tenant_id"], held["login_expires_at"], int(held.get("token_version", 0)))


_store: TicketStore | None = None


def create_ticket_store() -> TicketStore:
    """Redis when a client is kept, otherwise this process's memory: the choice ``create_bus`` makes."""
    if redis_client.configured:
        return RedisTicketStore(lambda: redis_client.client)
    if settings.redis_url:
        logger.warning(
            "Redis is configured but can't be used: WebSocket tickets are kept in this "
            "process's memory, so another worker refuses them",
        )
    return MemoryTicketStore()


def ticket_store() -> TicketStore:
    """The store in use, picked on first use (after startup has kept a Redis client, or found none)."""
    global _store
    if _store is None:
        _store = create_ticket_store()
    return _store


def use_ticket_store(store: TicketStore | None) -> None:
    """Use this store from now on; None picks one again on next use. For tests."""
    global _store
    _store = store


def _digest(ticket: str) -> str:
    return hashlib.sha256(ticket.encode()).hexdigest()


async def issue_ticket(user_id: str, tenant_id: str, login_expires_at: float | None, token_version: int = 0) -> str:
    """A new ticket for this login. Only its hash is kept. Raises TicketStoreUnavailableError."""
    ticket = secrets.token_urlsafe(32)
    held = WsTicket(user_id, tenant_id, login_expires_at, token_version)
    await ticket_store().put(_digest(ticket), held, TICKET_TTL_SECONDS)
    return ticket


async def redeem_ticket(ticket: str) -> WsTicket | None:
    """The login a ticket was issued for, taking the ticket: None for one that's unknown, used or expired.

    Raises TicketStoreUnavailableError when the store can't answer.
    """
    if not ticket or len(ticket) > _MAX_TICKET_LENGTH:
        return None
    return await ticket_store().take(_digest(ticket))
