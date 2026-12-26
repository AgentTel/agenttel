"""Failed sign-ins: throttled, never locked, so a password can't be guessed fast and the real user still gets in.

    POST /api/auth/login (each attempt is counted before its password is checked: reserved)
      ├─ this account from this client: PAIR_FAILURES within the window ──▶ 429 with Retry-After;
      │                                                                       the password isn't checked
      ├─ this account from any client past ACCOUNT_SLOW_AFTER, or this ────▶ waits first, longer each
      │  client on any accounts past CLIENT_SLOW_AFTER                        time, up to MAX_DELAY_SECONDS
      ├─ wrong password, or nobody by that name ───────────────────────────▶ 401; the attempt stays counted
      └─ right password ───────────────────────────────────────────────────▶ signed in, even while slowed;
                                                                               the account's counts forgotten

Only a pair (one account, one client) is ever refused, so an attacker failing on purpose holds back
their own address, not the real user's, and one client failing doesn't stop another behind the same
address. Past the account and client thresholds an attempt is only slowed: DELAY_BASE_SECONDS once past,
doubling with each attempt after, capped at MAX_DELAY_SECONDS, and a right password still signs in. The
wait comes before a password-check place is taken (auth/dependencies.password_turn), so slowed attempts
don't use up the places everyone else needs.

Each attempt is counted before its password is checked, in one step (INCR, then compare), so a burst of
requests sent at once gets no more guesses than the same requests one after another. A right password
takes its own attempt back: the account's counts and its pairs are forgotten, and the client's count goes
back down by one. agenttel reset-password and a password change forget the account's counts too.

An account is the user signing in, found by username or email, so both count as one. A name nobody has
is counted as it would match if someone had it (AuthStorage.get_user_signing_in): with an @, as an email
is, ignoring capitals and the spaces around it; without, as a username is, exactly as typed. So a 429
can't tell who exists. A client is its address as middleware/client_address.py reads it
(TRUSTED_PROXIES), so the clients behind the bundled nginx are each counted on their own.

A count lasts WINDOW_SECONDS from its first attempt. Counts are kept in Redis when it's there, so every
instance shares them, under the SHA-256 of the account and address. Without Redis, or when it fails,
this process counts in memory.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from agenttel_server.platform.redis_client import redis_client

logger = logging.getLogger(__name__)

PAIR_FAILURES = 10  # attempts at one account from one client in a window: past this, 429
ACCOUNT_SLOW_AFTER = 10  # attempts at one account from any clients before each is slowed
CLIENT_SLOW_AFTER = 30  # attempts from one client on any accounts before each is slowed
DELAY_BASE_SECONDS = 0.5  # the first slowed attempt's wait, doubled for each after it
MAX_DELAY_SECONDS = 4.0
WINDOW_SECONDS = 15 * 60  # a count is forgotten this long after its first attempt
MEMORY_KEPT = 100_000  # counts this process keeps without Redis, the oldest dropped first
REDIS_WAIT_SECONDS = 1.0
KEY_PREFIX = "agenttel:login-failures:"

# key -> (attempts, monotonic time of the first)
_memory: OrderedDict[str, tuple[int, float]] = OrderedDict()


class TooManyFailuresError(Exception):
    """This account from this client has its limit; ``retry_after`` is in seconds."""

    def __init__(self, retry_after: int) -> None:
        super().__init__("too many failed sign-ins")
        self.retry_after = retry_after


@dataclass(frozen=True)
class Attempt:
    """One sign-in attempt, counted already."""

    account: str  # the account's key
    pairs: str  # the start of every key of this account's pairs
    pair: str  # this account from this client
    client: str  # the client's key
    delay: float  # seconds to wait before the password is checked


def _redis() -> Any:
    """The shared Redis client, or None."""
    return redis_client.client


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def account_subject(user_id: str | None, name: str) -> str:
    """Who a sign-in counts against: the user's id, or the name as it would match when nobody has it."""
    if user_id:
        return f"user:{user_id}"
    return "email:" + name.strip().lower() if "@" in name else "name:" + name


def _account_key(subject: str) -> str:
    return KEY_PREFIX + "account:" + _hash(subject)


def _pairs_prefix(subject: str) -> str:
    return KEY_PREFIX + "pair:" + _hash(subject) + ":"


def _client_key(address: str) -> str:
    return KEY_PREFIX + "client:" + _hash(address)


def delay_for(attempts_before: int, slow_after: int) -> float:
    """The wait for an attempt with ``attempts_before`` ahead of it in the window, past ``slow_after``."""
    past = attempts_before - slow_after
    if past < 0:
        return 0.0
    return min(MAX_DELAY_SECONDS, DELAY_BASE_SECONDS * 2 ** min(past, 16))


# --- in this process ------------------------------------------------------------------------------


def _memory_count(key: str) -> tuple[int, float]:
    """(attempts, seconds until they're forgotten) for ``key`` in this process."""
    found = _memory.get(key)
    if found is None:
        return 0, 0.0
    attempts, first = found
    left = WINDOW_SECONDS - (time.monotonic() - first)
    if left <= 0:
        del _memory[key]
        return 0, 0.0
    return attempts, left


def _memory_add(key: str, by: int = 1) -> tuple[int, float]:
    """Add to ``key``'s count, with no await, so no other attempt here runs in between. (count, seconds left)."""
    attempts, left = _memory_count(key)
    now = time.monotonic()
    first = now - (WINDOW_SECONDS - left) if attempts else now
    attempts = max(0, attempts + by)
    if attempts == 0:
        _memory.pop(key, None)
        return 0, 0.0
    _memory[key] = (attempts, first)
    _memory.move_to_end(key)
    while len(_memory) > MEMORY_KEPT:
        _memory.popitem(last=False)
    return attempts, WINDOW_SECONDS - (now - first)


# --- in Redis -------------------------------------------------------------------------------------


async def _redis_add(client: Any, keys: list[str]) -> list[tuple[int, float]]:
    """INCR each key in one transaction, starting its window if it's new. (count, seconds left) each."""
    pipe = client.pipeline(transaction=True)
    for key in keys:
        pipe.incr(key)
        pipe.expire(key, WINDOW_SECONDS, nx=True)
        pipe.ttl(key)
    answers = await pipe.execute()
    return [(int(answers[i]), float(max(answers[i + 2], 0))) for i in range(0, len(answers), 3)]


async def _redis_forget(client: Any, account: str, pairs: str) -> None:
    doomed = [account] + [key async for key in client.scan_iter(match=pairs + "*", count=500)]
    await client.delete(*doomed)


async def _redis_take_back(client: Any, key: str) -> None:
    if int(await client.decr(key)) <= 0:
        await client.delete(key)


async def _in_redis(what: str, call: Callable[[Any], Awaitable[Any]], client: Any = None) -> tuple[bool, Any]:
    """Run ``call`` on Redis (``client``, else the shared one): (True, its answer), or (False, None) when
    there's none or it fails."""
    client = client if client is not None else _redis()
    if client is None:
        return False, None
    try:
        return True, await asyncio.wait_for(call(client), REDIS_WAIT_SECONDS)
    except Exception as exc:  # noqa: BLE001 - a Redis that fails or doesn't answer: count here
        logger.warning("Sign-in limit: Redis didn't %s (%s); counting in this process", what, str(exc) or type(exc).__name__)
        return False, None


async def _add(keys: list[str]) -> list[tuple[int, float]]:
    done, counts = await _in_redis("count an attempt", lambda client: _redis_add(client, keys))
    if done:
        return counts
    return [_memory_add(key) for key in keys]


async def _forget(account: str, pairs: str, redis: Any = None) -> None:
    for key in [account, *[key for key in _memory if key.startswith(pairs)]]:
        _memory.pop(key, None)
    await _in_redis("forget a count", lambda client: _redis_forget(client, account, pairs), redis)


# --- the API --------------------------------------------------------------------------------------


async def reserve(user_id: str | None, name: str, address: str) -> Attempt:
    """Count this attempt before its password is checked.

    Raises TooManyFailuresError when this account from this client is past PAIR_FAILURES; nothing else is
    counted then. Otherwise the attempt counts for the account and the client too, and ``delay`` says how
    long to wait before the password is checked.
    """
    subject = account_subject(user_id, name)
    pairs = _pairs_prefix(subject)
    pair = pairs + _hash(address)
    [(pair_attempts, pair_left)] = await _add([pair])
    if pair_attempts > PAIR_FAILURES:
        raise TooManyFailuresError(max(1, math.ceil(pair_left)))
    account, client = _account_key(subject), _client_key(address)
    (account_attempts, _), (client_attempts, _) = await _add([account, client])
    delay = max(delay_for(account_attempts - 1, ACCOUNT_SLOW_AFTER), delay_for(client_attempts - 1, CLIENT_SLOW_AFTER))
    return Attempt(account=account, pairs=pairs, pair=pair, client=client, delay=delay)


async def signed_in(attempt: Attempt) -> None:
    """A right password: the account's counts and pairs forgotten, and the client's attempt taken back."""
    await _forget(attempt.account, attempt.pairs)
    done, _ = await _in_redis("take an attempt back", lambda client: _redis_take_back(client, attempt.client))
    if not done:
        _memory_add(attempt.client, -1)


async def not_checked(attempt: Attempt) -> None:
    """The attempt's password was never checked (no place free for it): it doesn't count."""
    for key in (attempt.pair, attempt.account, attempt.client):
        done, _ = await _in_redis("take an attempt back", lambda client, key=key: _redis_take_back(client, key))
        if not done:
            _memory_add(key, -1)


async def forget_account(user_id: str, redis: Any = None) -> None:
    """Forget a user's counts, from every client: their password was just reset or changed. ``redis`` is a
    client of the caller's own (the reset-password command's), else the shared one."""
    subject = account_subject(user_id, "")
    await _forget(_account_key(subject), _pairs_prefix(subject), redis)
