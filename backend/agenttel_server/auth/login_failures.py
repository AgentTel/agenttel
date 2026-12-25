"""Failed sign-ins, counted per account and per client, so a password can't be guessed fast.

    POST /api/auth/login
      ├─ the account or the client has its limit of failures ─▶ 429 with Retry-After; the password
      │                                                         isn't checked
      ├─ wrong password, or nobody by that name ──────────────▶ 401; one more failure for the account
      │                                                         and for the client
      └─ right password ──────────────────────────────────────▶ the account's failures forgotten

An account is the user signing in, found by username or email, so both count as one; a name nobody
has counts as an account of its own, and is refused the same way, so a 429 doesn't tell who exists.
A client is its address as middleware/client_address.py reads it (TRUSTED_PROXIES), so the clients
behind the bundled nginx are each counted on their own. A client's failures stay when it signs in,
so signing in to one account doesn't buy more guesses at others.

Each count is kept until WINDOW_SECONDS pass with no new failure. Refused attempts don't add to it,
so a limit ends WINDOW_SECONDS after the failure that reached it. Anyone who can reach the sign-in page
can hold an account at its limit by failing on purpose; the person waits for it to end. That is the
price of a limit per account, which no number of clients gets around.

Counts are kept in Redis when it's there, so every instance shares them, under the SHA-256 of the
account or address. Without Redis, or when it fails, this process counts in memory.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import time
from collections import OrderedDict
from typing import Any

from agenttel_server.platform.redis_client import redis_client

logger = logging.getLogger(__name__)

ACCOUNT_FAILURES = 10  # failed sign-ins for one account before it is refused for a while
CLIENT_FAILURES = 30  # failed sign-ins from one client, on any accounts
WINDOW_SECONDS = 15 * 60  # a count is forgotten this long after its latest failure
MEMORY_KEPT = 100_000  # counts this process keeps without Redis, the oldest dropped first
REDIS_WAIT_SECONDS = 1.0
KEY_PREFIX = "agenttel:login-failures:"

# key -> (failures, monotonic time of the latest)
_memory: OrderedDict[str, tuple[int, float]] = OrderedDict()


class TooManyFailuresError(Exception):
    """The account or client has its limit of failures; ``retry_after`` is in seconds."""

    def __init__(self, retry_after: int) -> None:
        super().__init__("too many failed sign-ins")
        self.retry_after = retry_after


def _redis() -> Any:
    """The shared Redis client, or None."""
    return redis_client.client


def account_key(user_id: str | None, name: str) -> str:
    """The account a sign-in counts against: the user's id, or the name given when nobody has it."""
    subject = f"user:{user_id}" if user_id else f"name:{name.strip().lower()}"
    return KEY_PREFIX + "account:" + hashlib.sha256(subject.encode()).hexdigest()


def client_key(address: str) -> str:
    return KEY_PREFIX + "client:" + hashlib.sha256(address.encode()).hexdigest()


def _limit(key: str) -> int:
    return ACCOUNT_FAILURES if ":account:" in key else CLIENT_FAILURES


# --- in this process ------------------------------------------------------------------------------


def _memory_count(key: str) -> tuple[int, float]:
    """(failures, seconds until they're forgotten) for ``key`` in this process."""
    found = _memory.get(key)
    if found is None:
        return 0, 0.0
    failures, latest = found
    left = WINDOW_SECONDS - (time.monotonic() - latest)
    if left <= 0:
        del _memory[key]
        return 0, 0.0
    return failures, left


def _memory_add(key: str) -> None:
    failures, _ = _memory_count(key)
    _memory[key] = (failures + 1, time.monotonic())
    _memory.move_to_end(key)
    while len(_memory) > MEMORY_KEPT:
        _memory.popitem(last=False)


# --- in Redis -------------------------------------------------------------------------------------


async def _redis_counts(client: Any, keys: list[str]) -> list[tuple[int, float]]:
    pipe = client.pipeline(transaction=False)
    for key in keys:
        pipe.get(key)
        pipe.ttl(key)
    answers = await pipe.execute()
    return [
        (int(answers[i] or 0), float(max(answers[i + 1], 0)) if answers[i] else 0.0)
        for i in range(0, len(answers), 2)
    ]


async def _redis_add(client: Any, keys: list[str]) -> None:
    pipe = client.pipeline(transaction=True)
    for key in keys:
        pipe.incr(key)
        pipe.expire(key, WINDOW_SECONDS)
    await pipe.execute()


async def _in_redis(what: str, call) -> bool:
    """Run ``call`` on Redis; False when there's none or it fails, so this process counts instead."""
    client = _redis()
    if client is None:
        return False
    try:
        await asyncio.wait_for(call(client), REDIS_WAIT_SECONDS)
    except Exception as exc:  # noqa: BLE001 - a Redis that fails or doesn't answer: count here
        logger.warning("Sign-in limit: Redis didn't %s (%s); counting in this process", what, str(exc) or type(exc).__name__)
        return False
    return True


# --- the API --------------------------------------------------------------------------------------


async def check(*keys: str) -> None:
    """Raise TooManyFailuresError when any of these keys has its limit of failures."""
    counts: list[tuple[int, float]] = []

    async def read(client: Any) -> None:
        counts.extend(await _redis_counts(client, list(keys)))

    if not await _in_redis("read the count", read):
        counts = [_memory_count(key) for key in keys]
    waits = [left for key, (failures, left) in zip(keys, counts) if failures >= _limit(key)]
    if waits:
        raise TooManyFailuresError(max(1, math.ceil(max(waits))))


async def failed(*keys: str) -> None:
    """One more failure for each of these keys."""
    if not await _in_redis("count a failure", lambda client: _redis_add(client, list(keys))):
        for key in keys:
            _memory_add(key)


async def forget(key: str) -> None:
    """The key's failures forgotten, in Redis and here."""
    _memory.pop(key, None)
    await _in_redis("forget a count", lambda client: client.delete(key))
