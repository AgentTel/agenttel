"""Failed sign-ins: limits that hold however many requests arrive at once, so a password can't be guessed fast.

    POST /api/auth/login
      ├─ this client has CLIENT_CHECKS password checks running here ──────▶ 429, Retry-After 1
      ├─ counted, in one step (reserve), before the password is checked:
      │    ├─ this client past CLIENT_FAILURES attempts ──────────────────▶ 429 until its window ends
      │    ├─ this account from this client past PAIR_FAILURES ───────────▶ 429 until the window ends
      │    └─ this account past ACCOUNT_PACED_AFTER, before its "not ─────▶ 429 with Retry-After of a
      │       before" time                                                   few seconds at most
      ├─ wrong password, or nobody by that name ─────────────────────────▶ 401; the attempt stays counted
      └─ right password ──────────────────────────────────────────────────▶ signed in; the account's
                                                                              counts forgotten

Pacing, not sleeping. A wait inside each request would slow each attempt but not limit how many run at
once. Instead, once an account has more than ACCOUNT_PACED_AFTER attempts in its window, each attempt
that gets through sets the account's "not before" time: PACE_BASE_SECONDS after it, doubling with each
attempt after, capped at PACE_MAX_SECONDS. An attempt before that time is refused with no password
check, so an account gets about ACCOUNT_PACED_AFTER + WINDOW_SECONDS / PACE_MAX_SECONDS guesses a window
(225 or so) however many addresses send them. A person retries after a few seconds and the right password
works, while nobody else is guessing at that moment: someone who keeps guessing without a pause can keep
taking each opening first, so while they do, the real user sees 429 too.

Per client. A client is its address as middleware/client_address.py reads it (TRUSTED_PROXIES; an IPv6
address counts by its /64). One client gets at most CLIENT_CHECKS password checks running at once in
each process, so it can't fill the places every sign-in needs (auth/dependencies.password_place), and
at most CLIENT_FAILURES attempts in a window, on any accounts. One account from one client gets
PAIR_FAILURES. None of these touch another client: a right password from somewhere else still works.
Behind a proxy that isn't in TRUSTED_PROXIES every client is that proxy's one address, and shares these.

Each attempt is counted before its password is checked, in one step (a Lua script in Redis; no await
between read and write in memory), so a burst sent at once gets no more guesses than the same requests
one after another. A right password forgets the account's counts and takes its own attempt off the
client's. An attempt whose password was never checked (no place free) is taken back, as one step too.
agenttel reset-password and a password change forget the account's counts.

An account is the user signing in, found by username or email, so both count as one. A name nobody has
is counted by the rule the lookup itself follows (AuthStorage.get_user_signing_in): a username can't have
an @ (auth/models.Username) and an email always has one, so a name with an @ is an email, ignoring
capitals and the spaces around it, and one without is a username, exactly as typed. "Ops@Team" and
"ops@team" are one count whether or not someone has that email. A user made before usernames refused an
@ can still have one; for that name alone, another capitalisation counts apart.

What the counts can tell: someone who fails at a username until it's refused, then at an email, learns
whether both belong to one account (the email is refused at once), and so that the account exists.
Counting the two apart would close that and give every account twice the guesses.

A count lasts WINDOW_SECONDS from its account's or client's first attempt. Counts are kept in Redis when
it's there, so every instance shares them: one hash per account (its count, its "not before" time, and
its pairs), so forgetting one is a single delete. Without Redis, or when it fails, this process counts
in memory, and a restart forgets those counts.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import math
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from agenttel_server.platform.redis_client import redis_client

logger = logging.getLogger(__name__)

PAIR_FAILURES = 10  # attempts at one account from one client in a window: past this, 429
ACCOUNT_PACED_AFTER = 10  # attempts at one account from any clients before each is paced
PACE_BASE_SECONDS = 0.5  # the gap the first paced attempt sets, doubled for each after it
PACE_MAX_SECONDS = 4.0
CLIENT_FAILURES = 100  # attempts from one client on any accounts in a window: past this, 429
CLIENT_CHECKS = 4  # password checks one client may have running at once in this process
WINDOW_SECONDS = 15 * 60  # counts are forgotten this long after their first attempt
MEMORY_KEPT = 100_000  # accounts, and clients, this process keeps without Redis, the oldest dropped first
REDIS_WAIT_SECONDS = 1.0
KEY_PREFIX = "agenttel:login-failures:"

Refusal = Literal["client", "pair", "paced"]


class TooManyFailuresError(Exception):
    """An attempt refused before its password is checked; ``retry_after`` is in seconds."""

    def __init__(self, why: Refusal, retry_after: int) -> None:
        super().__init__(f"too many failed sign-ins ({why})")
        self.why = why
        self.retry_after = retry_after


class ClientBusyError(Exception):
    """This client has CLIENT_CHECKS password checks running here already."""


@dataclass(frozen=True)
class Attempt:
    """One sign-in attempt, counted already."""

    account: str  # the account's key
    pair: str  # this client's field in it
    client: str  # the client's key


def _redis() -> Any:
    """The shared Redis client, or None."""
    return redis_client.client


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def account_subject(user_id: str | None, name: str) -> str:
    """Who a sign-in counts against: the user's id, or the name as the lookup would match it when nobody
    has it (the module docstring)."""
    if user_id:
        return f"user:{user_id}"
    return "email:" + name.strip().lower() if "@" in name else "name:" + name


def _account_key(subject: str) -> str:
    return KEY_PREFIX + "account:" + _hash(subject)


def _client_key(address: str) -> str:
    return KEY_PREFIX + "client:" + _hash(address)


def pace_after(attempts: int) -> float:
    """The gap an attempt sets when it's the account's ``attempts``-th in its window: 0 up to the threshold."""
    past = attempts - ACCOUNT_PACED_AFTER
    if past <= 0:
        return 0.0
    return min(PACE_MAX_SECONDS, PACE_BASE_SECONDS * 2 ** min(past - 1, 16))


def _seconds(ms: float) -> int:
    return max(1, math.ceil(ms / 1000))


# --- password checks running, per client, in this process ---------------------------------------

_checks: dict[str, int] = {}


@contextlib.asynccontextmanager
async def check_slot(address: str) -> AsyncIterator[None]:
    """One of this client's CLIENT_CHECKS places for a password check here, held while the block runs.

    Raises ClientBusyError when they're all taken. Per process, as the places it protects are."""
    running = _checks.get(address, 0)
    if running >= CLIENT_CHECKS:
        raise ClientBusyError
    _checks[address] = running + 1
    try:
        yield
    finally:
        left = _checks.get(address, 1) - 1
        if left > 0:
            _checks[address] = left
        else:
            _checks.pop(address, None)


# --- in this process ------------------------------------------------------------------------------


@dataclass
class _Account:
    first: float  # monotonic seconds of its first attempt
    attempts: int = 0
    not_before: float = 0.0  # monotonic seconds
    pairs: dict[str, int] = field(default_factory=dict)


_accounts: OrderedDict[str, _Account] = OrderedDict()
_clients: OrderedDict[str, tuple[int, float]] = OrderedDict()  # key -> (attempts, monotonic first)


def _now() -> float:
    return time.monotonic()


def _live_account(key: str, now: float) -> _Account | None:
    found = _accounts.get(key)
    if found is not None and now - found.first >= WINDOW_SECONDS:
        del _accounts[key]
        return None
    return found


def _live_client(key: str, now: float) -> tuple[int, float]:
    found = _clients.get(key)
    if found is None or now - found[1] >= WINDOW_SECONDS:
        _clients.pop(key, None)
        return 0, now
    return found


def _trim(kept: OrderedDict[str, Any]) -> None:
    while len(kept) > MEMORY_KEPT:
        kept.popitem(last=False)


def _memory_reserve(account: str, pair: str, client: str) -> tuple[str, float]:
    """reserve's checks and counts in this process, with no await: ("ok", 0) or (refusal, ms to wait)."""
    now = _now()
    client_attempts, client_first = _live_client(client, now)
    if client_attempts >= CLIENT_FAILURES:
        return "client", (WINDOW_SECONDS - (now - client_first)) * 1000
    found = _live_account(account, now)
    if found is not None:
        if found.pairs.get(pair, 0) >= PAIR_FAILURES:
            return "pair", (WINDOW_SECONDS - (now - found.first)) * 1000
        if found.attempts >= ACCOUNT_PACED_AFTER and now < found.not_before:
            return "paced", (found.not_before - now) * 1000
    else:
        found = _accounts[account] = _Account(first=now)
    found.attempts += 1
    found.pairs[pair] = found.pairs.get(pair, 0) + 1
    gap = pace_after(found.attempts)
    if gap:
        found.not_before = now + gap
    _accounts.move_to_end(account)
    _clients[client] = (client_attempts + 1, client_first)
    _clients.move_to_end(client)
    _trim(_accounts)
    _trim(_clients)
    return "ok", 0.0


def _memory_take_back(attempt: Attempt, *, account_too: bool) -> None:
    now = _now()
    if account_too and (found := _live_account(attempt.account, now)) is not None:
        found.attempts = max(0, found.attempts - 1)
        left = found.pairs.get(attempt.pair, 0) - 1
        if left > 0:
            found.pairs[attempt.pair] = left
        else:
            found.pairs.pop(attempt.pair, None)
        if found.attempts <= ACCOUNT_PACED_AFTER:
            found.not_before = 0.0
        if found.attempts == 0:
            del _accounts[attempt.account]
    attempts, first = _live_client(attempt.client, now)
    if attempts > 1:
        _clients[attempt.client] = (attempts - 1, first)
    else:
        _clients.pop(attempt.client, None)


# --- in Redis -------------------------------------------------------------------------------------

# KEYS: account hash, client key. ARGV: pair field, then the limits. Times from Redis's own clock, so
# every instance paces by one clock. Returns {"ok", 0} or {refusal, ms to wait}.
_RESERVE = """
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local window_ms = tonumber(ARGV[2]) * 1000
local client = tonumber(redis.call('GET', KEYS[2]) or '0')
if client >= tonumber(ARGV[6]) then return {'client', redis.call('PTTL', KEYS[2])} end
if tonumber(redis.call('HGET', KEYS[1], ARGV[1]) or '0') >= tonumber(ARGV[3]) then
  return {'pair', redis.call('PTTL', KEYS[1])}
end
local paced_after = tonumber(ARGV[4])
local attempts = tonumber(redis.call('HGET', KEYS[1], 'n') or '0')
local not_before = tonumber(redis.call('HGET', KEYS[1], 'nb') or '0')
if attempts >= paced_after and now < not_before then return {'paced', not_before - now} end
attempts = redis.call('HINCRBY', KEYS[1], 'n', 1)
redis.call('HINCRBY', KEYS[1], ARGV[1], 1)
if redis.call('PTTL', KEYS[1]) < 0 then redis.call('PEXPIRE', KEYS[1], window_ms) end
if attempts > paced_after then
  local gap = math.min(tonumber(ARGV[7]), tonumber(ARGV[5]) * 2 ^ math.min(attempts - paced_after - 1, 16))
  redis.call('HSET', KEYS[1], 'nb', now + math.floor(gap))
end
redis.call('INCR', KEYS[2])
if redis.call('PTTL', KEYS[2]) < 0 then redis.call('PEXPIRE', KEYS[2], window_ms) end
return {'ok', 0}
"""

# KEYS: account hash, client key. ARGV: pair field, whether to take the account's attempt back too, the
# pacing threshold. Each count goes down by one and is deleted at 0, all in one step.
_TAKE_BACK = """
if ARGV[2] == '1' and redis.call('EXISTS', KEYS[1]) == 1 then
  local attempts = redis.call('HINCRBY', KEYS[1], 'n', -1)
  if redis.call('HINCRBY', KEYS[1], ARGV[1], -1) <= 0 then redis.call('HDEL', KEYS[1], ARGV[1]) end
  if attempts <= tonumber(ARGV[3]) then redis.call('HDEL', KEYS[1], 'nb') end
  if attempts <= 0 then redis.call('DEL', KEYS[1]) end
end
if redis.call('EXISTS', KEYS[2]) == 1 and redis.call('DECR', KEYS[2]) <= 0 then redis.call('DEL', KEYS[2]) end
return 1
"""


async def _redis_reserve(client: Any, account: str, pair: str, client_key: str) -> tuple[str, float]:
    why, wait = await client.eval(
        _RESERVE, 2, account, client_key, pair, WINDOW_SECONDS, PAIR_FAILURES, ACCOUNT_PACED_AFTER,
        int(PACE_BASE_SECONDS * 1000), CLIENT_FAILURES, int(PACE_MAX_SECONDS * 1000),
    )
    return str(why), float(max(int(wait), 0))


async def _redis_take_back(client: Any, attempt: Attempt, *, account_too: bool) -> None:
    await client.eval(_TAKE_BACK, 2, attempt.account, attempt.client, attempt.pair, "1" if account_too else "0",
                      ACCOUNT_PACED_AFTER)


Outcome = Literal["done", "no redis", "failed"]


async def _in_redis(what: str, call: Callable[[Any], Awaitable[Any]], client: Any = None) -> tuple[Outcome, Any]:
    """Run ``call`` on Redis (``client``, else the shared one): ("done", its answer), ("no redis", None)
    when there's none, or ("failed", None) when it fails or doesn't answer."""
    client = client if client is not None else _redis()
    if client is None:
        return "no redis", None
    try:
        return "done", await asyncio.wait_for(call(client), REDIS_WAIT_SECONDS)
    except Exception as exc:  # noqa: BLE001 - a Redis that fails or doesn't answer: count here
        logger.warning("Sign-in limit: Redis didn't %s (%s); counting in this process", what, str(exc) or type(exc).__name__)
        return "failed", None


# --- the API --------------------------------------------------------------------------------------


async def reserve(user_id: str | None, name: str, address: str) -> Attempt:
    """Count this attempt before its password is checked.

    Raises TooManyFailuresError, counting nothing, when the client is past CLIENT_FAILURES, this account
    from this client past PAIR_FAILURES, or the account paced and its "not before" time not yet come.
    """
    subject = account_subject(user_id, name)
    attempt = Attempt(account=_account_key(subject), pair="c:" + _hash(address), client=_client_key(address))
    outcome, answer = await _in_redis(
        "count an attempt", lambda client: _redis_reserve(client, attempt.account, attempt.pair, attempt.client),
    )
    why, wait_ms = answer if outcome == "done" else _memory_reserve(attempt.account, attempt.pair, attempt.client)
    if why != "ok":
        raise TooManyFailuresError(why, _seconds(wait_ms))  # type: ignore[arg-type]
    return attempt


async def signed_in(attempt: Attempt) -> None:
    """A right password: the account's counts forgotten, and the client's attempt taken back."""
    await _forget(attempt.account)
    outcome, _ = await _in_redis(
        "take an attempt back", lambda client: _redis_take_back(client, attempt, account_too=False),
    )
    if outcome != "done":
        _memory_take_back(attempt, account_too=False)


async def not_checked(attempt: Attempt) -> None:
    """The attempt's password was never checked (no place free for it): it doesn't count."""
    outcome, _ = await _in_redis(
        "take an attempt back", lambda client: _redis_take_back(client, attempt, account_too=True),
    )
    if outcome != "done":
        _memory_take_back(attempt, account_too=True)


async def _forget(account: str, redis: Any = None) -> Outcome:
    _accounts.pop(account, None)
    outcome, _ = await _in_redis("forget a count", lambda client: client.delete(account), redis)
    return outcome


async def forget_account(user_id: str, redis: Any = None) -> Outcome:
    """Forget a user's counts, from every client: their password was just reset or changed. ``redis`` is a
    client of the caller's own (the reset-password command's), else the shared one.

    "done": forgotten in Redis, for every instance. "no redis": forgotten in this process only (each
    process counts on its own then). "failed": Redis didn't answer, so the counts it holds stay until
    their window ends."""
    return await _forget(_account_key(account_subject(user_id, "")), redis)


def clear_memory() -> None:
    """Forget everything counted in this process (tests)."""
    _accounts.clear()
    _clients.clear()
    _checks.clear()
