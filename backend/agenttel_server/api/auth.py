"""Authentication and user management API routes."""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import time
from dataclasses import dataclass

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel
from ulid import ULID

from agenttel_server.auth import login_failures, ws_tickets
from agenttel_server.auth.dependencies import (
    PLATFORM_TENANT,
    caller_is_a_key,
    get_current_user,
    is_platform_admin,
    password_place,
    password_turn,
    refuse_a_suspended_tenant,
    require_role,
    security,
)
from agenttel_server.auth.errors import ForbiddenRole
from agenttel_server.auth.jwt import JWTError, JWTManager
from agenttel_server.auth.models import (
    ROLE_RANK,
    APIKeyCreate,
    APIKeyResponse,
    LoginRequest,
    NewPassword,
    Role,
    SignupRequest,
    TokenResponse,
    UserCreate,
    UserResponse,
)
from agenttel_server.auth.storage import (
    EmailTakenError,
    NewTeam,
    TeamNameTakenError,
    UsernameTakenError,
    auth_storage,
)
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.middleware.client_address import client_address
from agenttel_server.platform.context import set_tenant_id
from agenttel_server.platform.redis_client import redis_client

logger = logging.getLogger(__name__)

router = APIRouter()

_password_turn = Depends(password_turn, scope="function")  # its place is free again once the route is done

_MIN_USERNAME, _MAX_USERNAME = 3, 50  # UserCreate's limits
_SUFFIX_LENGTH = 7  # "-" and 3 random bytes in hex


@dataclass
class _Attempt:
    at: float  # on the monotonic clock
    let_through: bool = False  # while it's being decided; a refused one isn't kept


# Sign-up rate limiting: 5 an hour for each client (middleware/client_address.py), counted in Redis when
# it's there, so every instance shares one count; in this process's memory when it isn't, or fails. Memory
# holds every attempt this process let through or is still asking Redis about, so one that Redis doesn't
# count is held to the same five. Redis is told again of the ones let through each time it's asked, so
# those it missed count there too. By address, then by attempt ("<time made>:<random>").
_signup_attempts: dict[str, dict[str, _Attempt]] = {}
_SIGNUP_MAX_PER_HOUR = 5
_SIGNUP_WINDOW_SECONDS = 3600.0
_SIGNUP_KEY_PREFIX = "agenttel:signup:"
_SIGNUP_REDIS_WAIT_SECONDS = 1.0
_TOO_MANY_SIGNUPS = "Too many sign-up attempts. Try again later."


def _signup_redis():
    """The shared Redis client, or None. Read as ``client``, set only while it's connected."""
    return redis_client.client


async def _signups_in_redis(client, key: str, members: list[str]) -> int:
    """These attempts counted in a sorted set per address, in one MULTI: all added, each at the time it was
    made (one that's there already counts once), what's older than an hour dropped, the hour's count read,
    the key's expiry set."""
    pipe = client.pipeline(transaction=True)
    pipe.zadd(key, {member: float(member.partition(":")[0]) for member in members})
    pipe.zremrangebyscore(key, "-inf", time.time() - _SIGNUP_WINDOW_SECONDS)
    pipe.zcard(key)
    pipe.expire(key, int(_SIGNUP_WINDOW_SECONDS))
    return int((await pipe.execute())[2])


async def _uncount_in_redis(client, key: str, member: str) -> None:
    """A refused attempt taken out again, so refusals don't hold the count up. The refusal stands
    whether or not this works: at worst the attempt stays counted for its hour."""
    try:
        await asyncio.wait_for(client.zrem(key, member), _SIGNUP_REDIS_WAIT_SECONDS)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Sign-up limit: a refused attempt may stay counted in Redis (%s)", str(exc) or type(exc).__name__)


def _recent_attempts(address: str) -> dict[str, _Attempt]:
    """What this process remembers of the address's last hour."""
    now = time.monotonic()
    return {m: a for m, a in _signup_attempts.get(address, {}).items() if now - a.at < _SIGNUP_WINDOW_SECONDS}


def _note_in_memory(address: str, member: str) -> _Attempt:
    """This attempt noted in this process. What is over an hour old is dropped, and an address with nothing else."""
    now = time.monotonic()
    for other in [
        address for address, attempts in _signup_attempts.items()
        if now - max(a.at for a in attempts.values()) >= _SIGNUP_WINDOW_SECONDS
    ]:
        del _signup_attempts[other]
    attempt = _Attempt(now)
    _signup_attempts[address] = {**_recent_attempts(address), member: attempt}
    return attempt


def _forget_in_memory(address: str, member: str) -> None:
    attempts = _signup_attempts.get(address, {})
    attempts.pop(member, None)
    if not attempts:
        _signup_attempts.pop(address, None)


async def _check_signup_rate_limit(request: Request) -> None:
    """Enforce the sign-up limit for the client the request came from.

    Redis decides while it answers, counting what this process let through without it as well. An attempt it
    doesn't count is let through only if this process has let through, or is asking about, fewer than five others.
    """
    address = await client_address(request)
    client = _signup_redis()
    key, member = f"{_SIGNUP_KEY_PREFIX}{address}", f"{time.time():.6f}:{secrets.token_hex(4)}"
    attempt = _note_in_memory(address, member)  # before Redis is asked, so others at the same moment see it
    try:
        count = None
        if client is not None:
            # Not the others still being decided: one that is refused mustn't count
            members = [member, *(m for m, a in _recent_attempts(address).items() if a.let_through)]
            try:
                count = await asyncio.wait_for(_signups_in_redis(client, key, members), _SIGNUP_REDIS_WAIT_SECONDS)
            except Exception as exc:  # noqa: BLE001 - a Redis that fails or doesn't answer: count here
                logger.warning(
                    "Sign-up limit: Redis didn't count (%s); counting in this process", str(exc) or type(exc).__name__,
                )
        if count is None:
            count = len(_recent_attempts(address))
        attempt.let_through = count <= _SIGNUP_MAX_PER_HOUR
    finally:
        if not attempt.let_through:  # refused, or the request was cancelled
            _forget_in_memory(address, member)
    if not attempt.let_through:
        if client is not None:  # also when Redis gave no answer: it may have counted the attempt all the same
            await _uncount_in_redis(client, key, member)
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=_TOO_MANY_SIGNUPS)


def _get_jwt_manager() -> JWTManager:
    return JWTManager(
        secret_key=settings.jwt_secret_key,
        access_token_expire_minutes=settings.jwt_expire_minutes,
    )


# ------------------------------------------------------------------
# Registration & Login
# ------------------------------------------------------------------


@router.post("/register", response_model=UserResponse, status_code=201, dependencies=[_password_turn])
async def register(
    user: UserCreate,
    current_user: UserResponse = Depends(require_role(Role.ADMIN)),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
    x_api_key: str | None = Header(None),
):
    """Register a new user in the admin's own tenant (admin only).

    Only a person signed in can: someone a leaked key added could sign in and make a key that
    outlives the one that added them.
    """
    if caller_is_a_key(credentials, x_api_key):
        raise ForbiddenRole("Sign in to add a user: a key can't")
    user = user.model_copy(update={"tenant_id": current_user.tenant_id})
    try:
        return await auth_storage.create_user(user)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Username '{user.username}' or email '{user.email}' already exists",
        ) from exc


# Checked when nobody signs in as the name given, so that takes as long to refuse as a wrong
# password: a hash made as every password's is, of a password nobody has.
_NO_USER_HASH = JWTManager.hash_password(secrets.token_urlsafe(32))

# What a sign-in refused before its password is checked is told, by why (login_failures.reserve)
_SIGN_IN_REFUSED = {
    "client": "Too many failed sign-ins from your address. Try again later.",
    "pair": "Too many failed sign-ins. Try again later.",
    "paced": "Too many failed sign-ins for this account. Try again in a few seconds.",
}


@router.post("/login", response_model=TokenResponse)
async def login(form: LoginRequest, request: Request):
    """Sign in with a username or an email, and a password. Returns a JWT access token.

    Sign-up makes the username from the email and never shows it, so people sign in with the
    email: ``username`` is the user with that username, else the one with that email, ignoring
    capitals (AuthStorage.get_user_signing_in). No such user and a wrong password get the same
    answer, each after one bcrypt check at the cost every password has.

    Failed sign-ins are limited before any password is checked (auth/login_failures.py): a client
    gets a few checks running at once, then each attempt is counted in one step, and a client past
    its limit, an account from one client past its limit, or an account paced and asked too soon
    gets 429 with Retry-After. The password is then checked in one of password_place's places.
    """
    found = await auth_storage.get_user_signing_in(form.username)
    user, password_hash = found if found is not None else (None, _NO_USER_HASH)
    address = await client_address(request)
    try:
        async with login_failures.check_slot(address):
            try:
                attempt = await login_failures.reserve(user.id if user is not None else None, form.username, address)
            except login_failures.TooManyFailuresError as refused:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=_SIGN_IN_REFUSED[refused.why],
                    headers={"Retry-After": str(refused.retry_after)},
                ) from None
            try:
                async with password_place():
                    password_right = await JWTManager.verify_password_in_thread(form.password, password_hash)
            except HTTPException:  # no place free: 503, and the attempt, never checked, doesn't count
                await login_failures.not_checked(attempt)
                raise
    except login_failures.ClientBusyError:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many sign-ins at once from your address. Try again in a moment.",
            headers={"Retry-After": "1"},
        ) from None
    if user is None or not password_right:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password",
        )
    await login_failures.signed_in(attempt)
    if JWTManager.is_legacy_hash(password_hash):
        await auth_storage.upgrade_password_hash(user.id, password_hash, form.password)

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User account is deactivated",
        )
    await refuse_a_suspended_tenant(user.tenant_id)

    jwt_mgr = _get_jwt_manager()
    token = jwt_mgr.create_access_token(user.id, user.username, user.role.value, user.tenant_id, user.token_version)
    return TokenResponse(
        access_token=token,
        expires_in=settings.jwt_expire_minutes * 60,
    )


# ------------------------------------------------------------------
# Signup (public)
# ------------------------------------------------------------------


def _signup_enabled() -> None:
    """Off unless SIGNUP_ENABLED, which is off by default: sign-up would hand
    strangers a workspace on the server (and its LLM key), and a teammate who
    signs up lands in a new, empty tenant. Admins add teammates instead.

    A dependency, so it answers before the body is validated.
    """
    if not settings.signup_enabled:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Sign-up is turned off on this server. Ask an admin to add you.",
        )


def _username_from_email(email: str) -> str:
    """The part before the @, cut or filled to what ``UserCreate`` takes, with room for the suffix a taken name gets."""
    username = email.split("@")[0][:_MAX_USERNAME - _SUFFIX_LENGTH]
    if len(username) < _MIN_USERNAME:
        return f"{username or 'user'}-{secrets.token_hex(3)}"
    return username


def _slug_from_team_name(team_name: str) -> str:
    """The team name in lower case, each run of anything but a-z and 0-9 a "-".

    A name with none of those ("支付团队", "!!") gets a random slug: the empty one would be
    every such team's, and each after the first would read as taken.
    """
    slug = re.sub(r"[^a-z0-9]+", "-", team_name.lower()).strip("-")
    return slug or f"team-{secrets.token_hex(4)}"


# What sign-up refuses with; the form shows each as it is.
_EMAIL_HAS_AN_ACCOUNT = "That email already has an account. Sign in instead."
_TEAM_NAME_TAKEN = "That team name is taken. Pick another."
_USERNAME_TRIES = 3  # the name made from the email, then with a random suffix while another user has it


async def _create_team_admin(admin: UserCreate, team: NewTeam) -> UserResponse:
    """``admin`` and ``team``, made together. A username another user has gets a random suffix."""
    made_from_email = admin.username
    for _ in range(_USERNAME_TRIES - 1):
        try:
            return await auth_storage.create_user(admin, team=team)
        except UsernameTakenError:
            admin = admin.model_copy(update={"username": f"{made_from_email}-{secrets.token_hex(3)}"})
    return await auth_storage.create_user(admin, team=team)


# The turn before the limit: an attempt refused because the server is busy isn't one of the client's five.
@router.post(
    "/signup", response_model=TokenResponse, status_code=201, dependencies=[Depends(_signup_enabled), _password_turn],
)
async def signup(form: SignupRequest, request: Request):
    """Public sign-up: a new team (tenant) and its admin, made together. Returns a JWT.

    Refuses, in this order, an email that already has an account (ignoring capitals: Jane@ and
    jane@ are one address) and a team name that's taken, so someone signing up again hears
    about their email. A refusal leaves no team behind.
    """
    await _check_signup_rate_limit(request)
    admin = UserCreate(
        username=_username_from_email(form.email),
        password=form.password,
        email=form.email,
        role=Role.ADMIN,
        tenant_id=str(ULID()),
    )
    team = NewTeam(name=form.company_name, slug=form.org_slug or _slug_from_team_name(form.company_name))
    try:
        user = await _create_team_admin(admin, team)
    except EmailTakenError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_EMAIL_HAS_AN_ACCOUNT) from exc
    except TeamNameTakenError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_TEAM_NAME_TAKEN) from exc

    # Issue JWT
    jwt_mgr = _get_jwt_manager()
    token = jwt_mgr.create_access_token(user.id, user.username, user.role.value, user.tenant_id, user.token_version)
    return TokenResponse(
        access_token=token,
        expires_in=settings.jwt_expire_minutes * 60,
    )


# ------------------------------------------------------------------
# Auth Status (public)
# ------------------------------------------------------------------


# Anyone can ask, so one read per process per this long, and never a wait for a stuck database.
FIRST_RUN_CACHE_SECONDS = 5.0
FIRST_RUN_READ_SECONDS = 2.0
_first_run_cache: tuple[float, bool] | None = None  # (good until, on the monotonic clock; the answer)
_first_run_read: asyncio.Task[bool] | None = None  # the read under way: a burst of requests shares it


async def _first_run() -> bool:
    """Whether the install has yet to see a span: no service of its own tenant has a first sighting.

    Only PLATFORM_TENANT counts, whoever asks. Ingest records a service with its first
    span, and the read is one lookup by tenant on the services table. False in a
    read-only demo, and when the read fails: the login page must still load, and
    nobody should be walked through setup on a guess.
    """
    global _first_run_read
    if settings.read_only_demo:
        return False
    if _first_run_cache is not None and time.monotonic() < _first_run_cache[0]:
        return _first_run_cache[1]
    read = _first_run_read
    if read is None or read.done() or read.get_loop() is not asyncio.get_running_loop():
        read = _first_run_read = asyncio.create_task(_read_first_run())
    return await asyncio.shield(read)  # one caller going away doesn't cancel it for the others


async def _read_first_run() -> bool:
    """Runs as its own task, so the tenant it sets stays in the task's context."""
    global _first_run_cache
    set_tenant_id(PLATFORM_TENANT)
    try:
        sightings = await asyncio.wait_for(storage.service_sightings(), FIRST_RUN_READ_SECONDS)
        answer = sightings.first_seen is None
    except Exception:
        logger.warning("Service sightings unreadable for auth status; first_run is false", exc_info=True)
        answer = False
    _first_run_cache = (time.monotonic() + FIRST_RUN_CACHE_SECONDS, answer)
    return answer


@router.get("/status")
async def auth_status():
    """Whether authentication and sign-up are on, whether this is a read-only demo, and
    whether the install is on its first run. No auth required.

    A read-only demo has no sign-up, whatever SIGNUP_ENABLED says. ``quickstart_url``
    is where its "run it yourself" link points (QUICKSTART_URL), or null. ``first_run``
    is a boolean and nothing more: see ``_first_run``.
    """
    return {
        "data": {
            "auth_enabled": settings.auth_enabled,
            "signup_enabled": settings.signup_enabled and not settings.read_only_demo,
            "read_only_demo": settings.read_only_demo,
            "quickstart_url": settings.quickstart_url,
            "first_run": await _first_run(),
        },
        "error": None,
    }


# ------------------------------------------------------------------
# Current User
# ------------------------------------------------------------------


class MeResponse(UserResponse):
    """The caller's profile, and whether the install-wide settings are theirs to change."""

    is_platform_admin: bool


@router.get("/me", response_model=MeResponse)
async def get_me(current_user: UserResponse = Depends(get_current_user)):
    """Get the currently authenticated user's profile."""
    return MeResponse(**current_user.model_dump(), is_platform_admin=is_platform_admin(current_user))


class PasswordChange(BaseModel):
    current_password: str
    new_password: NewPassword


@router.post("/password", dependencies=[_password_turn])
async def change_password(
    body: PasswordChange,
    current_user: UserResponse = Depends(get_current_user),
) -> dict:
    """Change the signed-in user's password; the current one is required.

    Every sign-in made before ends, this one included (AuthStorage.set_password), so the answer carries a
    new login token for the caller to go on with. The user's API keys keep working.
    """
    found = await auth_storage.get_user_by_username(current_user.username)
    if found is None or not await JWTManager.verify_password_in_thread(body.current_password, found[1]):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Current password is wrong")
    version = await auth_storage.set_password(current_user.id, body.new_password)
    await login_failures.forget_account(current_user.id)
    data: dict[str, object] = {"changed": True}
    if settings.auth_enabled and version is not None:
        # The version this change set, not a fresh read: a reset made since ends this sign-in too
        data["access_token"] = _get_jwt_manager().create_access_token(
            current_user.id, current_user.username, current_user.role.value, current_user.tenant_id, version,
        )
        data["expires_in"] = settings.jwt_expire_minutes * 60
    return {"data": data, "error": None}


# ------------------------------------------------------------------
# WebSocket ticket
# ------------------------------------------------------------------


@router.post("/ws-ticket")
async def create_ws_ticket(
    response: Response,
    current_user: UserResponse = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
    x_api_key: str | None = Header(None),
) -> dict:
    """A one-time ticket to open ``/ws/events`` with: ``?ticket=<ticket>``.

    A browser can't set a header on a WebSocket and URLs are logged, so the socket takes this
    rather than the login itself. It is good for ``expires_in`` seconds and one socket, and that
    socket ends when the login it came from does. Only a person signed in gets one: a key has no
    such end. A read-only demo's visitor needs none (the socket takes them without), and with auth
    off no socket reads one. 503 when the ticket store can't answer. Never cached (``no-store``).
    """
    login_expires_at: float | None = None
    if settings.auth_enabled:
        if caller_is_a_key(credentials, x_api_key):
            raise ForbiddenRole("Sign in to open a live connection: a key can't")
        if credentials is None:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
        try:
            login_expires_at = float(_get_jwt_manager().verify_token(credentials.credentials)["exp"])
        except (JWTError, KeyError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired token") from exc
    try:
        ticket = await ws_tickets.issue_ticket(
            current_user.id, current_user.tenant_id, login_expires_at, current_user.token_version,
        )
    except ws_tickets.TicketStoreUnavailableError as exc:
        logger.warning("Couldn't issue a WebSocket ticket", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Couldn't issue a ticket: try again",
        ) from exc
    response.headers["Cache-Control"] = "no-store"
    return {"data": {"ticket": ticket, "expires_in": ws_tickets.TICKET_TTL_SECONDS}, "error": None}


# ------------------------------------------------------------------
# API Keys
# ------------------------------------------------------------------


@router.post("/api-keys", response_model=dict, status_code=201)
async def create_api_key_endpoint(
    key: APIKeyCreate,
    current_user: UserResponse = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
    x_api_key: str | None = Header(None),
):
    """Create an API key for the current user.

    Returns the raw key exactly once — it cannot be retrieved again. The key's
    role can't be higher than the user's own.

    Only a person signed in can: a leaked key mustn't make another that outlives it. What a
    key can still do here: list its owner's keys (names and roles, never a key itself) and
    revoke one that doesn't outrank it, itself included. A key made by a key before this rule
    keeps working until it is revoked: keys don't record which key made them.
    """
    if caller_is_a_key(credentials, x_api_key):
        raise ForbiddenRole("Sign in to create an API key: a key can't make one")
    if ROLE_RANK[key.role] > ROLE_RANK[current_user.role]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"A {current_user.role.value} can't create a {key.role.value} key",
        )
    key_response, raw_key = await auth_storage.create_api_key(current_user.id, key)
    return {
        "key": raw_key,
        "details": key_response.model_dump(),
    }


@router.get("/api-keys", response_model=list[APIKeyResponse])
async def list_api_keys_endpoint(
    current_user: UserResponse = Depends(get_current_user),
):
    """List all API keys belonging to the current user."""
    return await auth_storage.list_api_keys(current_user.id)


@router.delete("/api-keys/{key_id}", status_code=204)
async def delete_api_key_endpoint(
    key_id: str,
    current_user: UserResponse = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
    x_api_key: str | None = Header(None),
):
    """Delete an API key.

    A key can't revoke a key that outranks it: a leaked viewer key shouldn't take away the
    owner's admin key. Signed in as a person, any of their own keys can go, so someone
    demoted can still revoke the key they made before.
    """
    # Verify the key belongs to the current user
    keys = await auth_storage.list_api_keys(current_user.id)
    target = next((k for k in keys if k.id == key_id), None)
    if target is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="API key not found",
        )
    if caller_is_a_key(credentials, x_api_key) and ROLE_RANK[target.role] > ROLE_RANK[current_user.role]:
        raise ForbiddenRole(f"Requires role: {target.role.value}")
    await auth_storage.delete_api_key(key_id)


# ------------------------------------------------------------------
# User Management (admin only)
# ------------------------------------------------------------------


@router.get("/users", response_model=list[UserResponse])
async def list_users(
    current_user: UserResponse = Depends(require_role(Role.ADMIN)),
):
    """List the users of the admin's own tenant (admin only)."""
    return await auth_storage.list_users(current_user.tenant_id)
