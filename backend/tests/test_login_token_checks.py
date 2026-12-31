"""Login tokens are signed and checked with PyJWT; before, python-jose did it.

A token signed before the change has to keep working, so the tokens are the same bytes: the same header
(``{"alg":"HS256","typ":"JWT"}``), the same claims in the same order, ``exp`` and ``iat`` as whole seconds.
The fixtures below were signed by python-jose 3.5.0, the last version this server used. They are kept in
pieces so that no line holds a whole token.

What a token has to be is also unchanged: signed with this server's key, by the configured algorithm alone
(never ``none``, never one the token's header asks for), not expired and not before its ``nbf``, with no
leeway. No claim is required, and a future ``iat`` is not refused, as python-jose didn't.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import jwt
import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from httpx import ASGITransport, AsyncClient
from packaging.requirements import Requirement

from agenttel_server.auth import jwt as jwt_module
from agenttel_server.auth.dependencies import get_current_user
from agenttel_server.auth.jwt import JWTError, JWTManager
from agenttel_server.auth.models import Role, UserCreate
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.main import app
from agenttel_server.platform.context import clear_tenant_id

# Visibly fake, and long enough for HS256 (32 bytes or more).
KEY = "jwt-swap-fixture-key-not-a-secret-0000000000000000"
ISSUED = datetime(2026, 1, 1, tzinfo=timezone.utc)
CLAIMS = {"sub": "user-123", "username": "testuser", "role": "admin", "tid": "default", "ver": 0}

_HEADER = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
# Good until 2099: {**CLAIMS, "exp": 4070908800, "iat": 1767225600}
JOSE_TOKEN = ".".join((
    _HEADER,
    "eyJzdWIiOiJ1c2VyLTEyMyIsInVzZXJuYW1lIjoidGVzdHVzZXIiLCJyb2xlIjoiYWRtaW4iLCJ0aWQiOiJkZWZhdWx0Iiwi"
    "dmVyIjowLCJleHAiOjQwNzA5MDg4MDAsImlhdCI6MTc2NzIyNTYwMH0",
    "EkiSTVtXF_0A0bOLU2XBIz0EkCJ61pKXdldzvTx7W-A",
))
# Expired five minutes after it was signed: {**CLAIMS, "exp": 1767225900, "iat": 1767225600}
JOSE_EXPIRED = ".".join((
    _HEADER,
    "eyJzdWIiOiJ1c2VyLTEyMyIsInVzZXJuYW1lIjoidGVzdHVzZXIiLCJyb2xlIjoiYWRtaW4iLCJ0aWQiOiJkZWZhdWx0Iiwi"
    "dmVyIjowLCJleHAiOjE3NjcyMjU5MDAsImlhdCI6MTc2NzIyNTYwMH0",
    "7VXWm1RElcLf4zfO0AjnuZMiZsXjoEzj-NZDD7sA-tA",
))
UNTIL_2099 = {**CLAIMS, "exp": 4070908800, "iat": 1767225600}


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _segment(value: dict) -> str:
    return _b64(json.dumps(value, separators=(",", ":")).encode())


def by_hand(claims: dict, key: str = KEY, header: dict | None = None, digest=hashlib.sha256) -> str:
    """A token made to RFC 7515 with no JWT library: what any HS256 signer gives."""
    signing_input = f"{_segment(header or {'alg': 'HS256', 'typ': 'JWT'})}.{_segment(claims)}"
    signature = hmac.new(key.encode(), signing_input.encode(), digest).digest()
    return f"{signing_input}.{_b64(signature)}"


def unsigned(claims: dict, alg: str = "none") -> str:
    return f"{_segment({'alg': alg, 'typ': 'JWT'})}.{_segment(claims)}."


def _in(minutes: int) -> int:
    return int((datetime.now(timezone.utc) + timedelta(minutes=minutes)).timestamp())


@pytest.fixture
def manager() -> JWTManager:
    return JWTManager(KEY)


# --- Tokens from before the change ---------------------------------------------------------------


def test_a_token_python_jose_signed_still_verifies(manager):
    assert manager.verify_token(JOSE_TOKEN) == UNTIL_2099


def test_the_fixture_is_plain_hs256(manager):
    """The fixture is what the standard gives, so it doesn't depend on either library."""
    assert by_hand(UNTIL_2099) == JOSE_TOKEN


def test_a_new_token_is_the_same_bytes_python_jose_made(manager, monkeypatch):
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return ISSUED

    monkeypatch.setattr(jwt_module, "datetime", Frozen)
    minutes = int((datetime(2099, 1, 1, tzinfo=timezone.utc) - ISSUED).total_seconds() // 60)
    made = JWTManager(KEY, access_token_expire_minutes=minutes).create_access_token(
        "user-123", "testuser", "admin", "default", 0,
    )
    assert made == JOSE_TOKEN


def test_the_header_names_hs256_and_jwt(manager):
    token = manager.create_access_token("user-123", "testuser", "admin")
    assert jwt.get_unverified_header(token) == {"alg": "HS256", "typ": "JWT"}
    payload = manager.verify_token(token)
    assert list(payload) == ["sub", "username", "role", "tid", "ver", "exp", "iat"]
    assert isinstance(payload["exp"], int) and isinstance(payload["iat"], int)
    assert payload["exp"] - payload["iat"] == 60 * 60


# --- What is refused -----------------------------------------------------------------------------


def test_an_expired_token_is_refused(manager):
    with pytest.raises(jwt.ExpiredSignatureError):
        manager.verify_token(JOSE_EXPIRED)


def test_expiry_has_no_leeway(manager):
    with pytest.raises(JWTError):
        manager.verify_token(by_hand({**CLAIMS, "exp": int(datetime.now(timezone.utc).timestamp()) - 1}))


def test_another_key_is_refused():
    with pytest.raises(jwt.InvalidSignatureError):
        JWTManager("another-fixture-key-not-a-secret-00000000000000").verify_token(JOSE_TOKEN)


@pytest.mark.parametrize("alg", ["none", "None", "NONE", "nOnE"])
def test_an_unsigned_token_is_refused(manager, alg):
    with pytest.raises(JWTError):
        manager.verify_token(unsigned({**CLAIMS, "exp": _in(5)}, alg))


def test_a_manager_never_takes_none():
    with pytest.raises(ValueError):
        JWTManager(KEY, algorithm="none")


@pytest.mark.parametrize("alg, digest", [("HS384", hashlib.sha384), ("HS512", hashlib.sha512)])
def test_a_token_signed_by_another_algorithm_is_refused(manager, alg, digest):
    """Signed with the right key, but by an algorithm the server doesn't use: the header doesn't choose."""
    token = by_hand({**CLAIMS, "exp": _in(5)}, header={"alg": alg, "typ": "JWT"}, digest=digest)
    with pytest.raises(jwt.InvalidAlgorithmError):
        manager.verify_token(token)


def test_a_header_that_names_another_algorithm_over_an_hs256_signature_is_refused(manager):
    token = by_hand({**CLAIMS, "exp": _in(5)}, header={"alg": "RS256", "typ": "JWT"})
    with pytest.raises(jwt.InvalidAlgorithmError):
        manager.verify_token(token)


def test_a_tampered_payload_is_refused(manager):
    header, _, signature = JOSE_TOKEN.split(".")
    tampered = f"{header}.{_segment({**UNTIL_2099, 'role': 'admin', 'tid': 'another-tenant'})}.{signature}"
    with pytest.raises(jwt.InvalidSignatureError):
        manager.verify_token(tampered)


def test_a_tampered_signature_is_refused(manager):
    flipped = JOSE_TOKEN[:-2] + ("AA" if not JOSE_TOKEN.endswith("AA") else "BB")
    with pytest.raises(JWTError):
        manager.verify_token(flipped)


@pytest.mark.parametrize("token", ["", "not-a-token", "a.b", "a.b.c.d", f"{_HEADER}.e30.", "\u00e9.\u00e9.\u00e9"])
def test_what_isnt_a_token_is_refused(manager, token):
    with pytest.raises(JWTError):
        manager.verify_token(token)


def test_a_token_that_starts_later_is_refused(manager):
    with pytest.raises(jwt.ImmatureSignatureError):
        manager.verify_token(by_hand({**CLAIMS, "exp": _in(10), "nbf": _in(5)}))


def test_a_token_for_an_audience_is_refused(manager):
    """The server names no audience, so a token that does is for someone else."""
    with pytest.raises(jwt.InvalidAudienceError):
        manager.verify_token(by_hand({**CLAIMS, "exp": _in(5), "aud": "another-service"}))


@pytest.mark.parametrize("iat", ["soon", [1], {"at": 1}])
def test_an_iat_that_isnt_a_number_is_refused(manager, iat):
    with pytest.raises(jwt.InvalidIssuedAtError):
        manager.verify_token(by_hand({**CLAIMS, "exp": _in(5), "iat": iat}))


def test_a_subject_that_isnt_a_string_is_refused(manager):
    with pytest.raises(JWTError):
        manager.verify_token(by_hand({**CLAIMS, "sub": 123, "exp": _in(5)}))


# --- As python-jose had it -------------------------------------------------------------------------


def test_a_future_iat_is_taken(manager):
    """A server whose clock is a little ahead signs with an iat later than here: that's no reason to refuse."""
    assert manager.verify_token(by_hand({**CLAIMS, "exp": _in(10), "iat": _in(2)}))["sub"] == "user-123"


@pytest.mark.parametrize("iat", ["1767225600", 1767225600.5])
def test_an_iat_that_reads_as_a_whole_number_is_taken(manager, iat):
    assert manager.verify_token(by_hand({**CLAIMS, "exp": _in(5), "iat": iat}))["iat"] == iat


@pytest.mark.parametrize("missing", ["exp", "iat", "sub", "ver", "tid"])
def test_no_claim_is_required(manager, missing):
    """The library requires none; the server reads them after (a missing ``ver`` counts as 0)."""
    claims = {key: value for key, value in {**CLAIMS, "exp": _in(5), "iat": _in(0)}.items() if key != missing}
    assert manager.verify_token(by_hand(claims)) == claims


def test_each_check_gets_options_of_its_own(manager, monkeypatch):
    """The options go to PyJWT as a new dict on every call: no module holds one, no call sees another's,
    and changing one call's options changes nothing for the next."""
    seen = []
    real_decode = jwt.decode

    def decode(*args, **kwargs):
        seen.append(kwargs["options"])
        payload = real_decode(*args, **kwargs)
        kwargs["options"]["verify_exp"] = False  # a caller that changes them afterwards
        return payload

    monkeypatch.setattr(jwt_module.jwt, "decode", decode)
    token = by_hand({**CLAIMS, "exp": _in(5), "iat": _in(0)})
    manager.verify_token(token)
    manager.verify_token(token)
    JWTManager(KEY).verify_token(token)

    assert len(seen) == 3
    assert len({id(options) for options in seen}) == 3
    assert not any(options is value for options in seen for value in vars(jwt_module).values())
    monkeypatch.setattr(jwt_module.jwt, "decode", real_decode)
    with pytest.raises(jwt.ExpiredSignatureError):  # the change above reached no later check
        manager.verify_token(by_hand({**CLAIMS, "exp": _in(-1)}))


def test_a_check_leaves_its_options_as_it_gave_them(manager, monkeypatch):
    seen = []
    real_decode = jwt.decode

    def decode(*args, **kwargs):
        seen.append((kwargs["options"], dict(kwargs["options"])))
        return real_decode(*args, **kwargs)

    monkeypatch.setattr(jwt_module.jwt, "decode", decode)
    manager.verify_token(by_hand({**CLAIMS, "exp": _in(5), "iat": _in(2)}))
    [(options, as_given)] = seen
    assert options == as_given == {"verify_iat": False}


def test_jwt_error_is_every_error_the_library_raises():
    assert issubclass(jwt.InvalidTokenError, JWTError)
    assert issubclass(jwt.ExpiredSignatureError, JWTError)
    assert issubclass(jwt.InvalidKeyError, JWTError)


# --- Through the API -----------------------------------------------------------------------------


@pytest.fixture
async def auth_on(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    await auth_storage.initialize(storage.db)


@pytest.fixture
async def api():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


@pytest.fixture
async def user(auth_on):
    name = f"u{uuid.uuid4().hex[:10]}"
    return await auth_storage.create_user(UserCreate(
        username=name, email=f"{name}@example.com", password="a-fixture-password-1", role=Role.OPERATOR,
        tenant_id=f"jwt-{uuid.uuid4().hex[:8]}",
    ))


def _claims_of(user) -> dict:
    now = datetime.now(timezone.utc)
    return {
        "sub": user.id, "username": user.username, "role": "operator", "tid": user.tenant_id,
        "ver": user.token_version, "exp": int((now + timedelta(minutes=5)).timestamp()), "iat": int(now.timestamp()),
    }


async def _me(api: AsyncClient, token: str) -> int:
    clear_tenant_id()
    return (await api.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})).status_code


async def test_a_token_signed_as_before_signs_in(api, user):
    assert await _me(api, by_hand(_claims_of(user), settings.jwt_secret_key)) == 200


async def test_a_fresh_login_token_signs_in(api, user):
    clear_tenant_id()
    resp = await api.post("/api/auth/login", json={"username": user.username, "password": "a-fixture-password-1"})
    assert resp.status_code == 200, resp.text
    token = resp.json()["access_token"]
    assert jwt.get_unverified_header(token) == {"alg": "HS256", "typ": "JWT"}
    assert await _me(api, token) == 200


async def test_a_refused_token_is_401(api, user):
    claims = _claims_of(user)
    header, _, signature = by_hand(claims, settings.jwt_secret_key).split(".")
    refused = {
        "unsigned": unsigned(claims),
        "another algorithm": by_hand(
            claims, settings.jwt_secret_key, header={"alg": "HS512", "typ": "JWT"}, digest=hashlib.sha512,
        ),
        "another key": by_hand(claims, "another-fixture-key-not-a-secret-00000000000000"),
        "tampered": f"{header}.{_segment({**claims, 'role': 'admin'})}.{signature}",
        "expired": by_hand({**claims, "exp": int(datetime.now(timezone.utc).timestamp()) - 1}, settings.jwt_secret_key),
        "not a token": "not-a-token",
    }
    assert {name: await _me(api, token) for name, token in refused.items()} == dict.fromkeys(refused, 401)


@pytest.mark.parametrize("sub", ["missing", None, 123, "", ["user-123"]], ids=repr)
async def test_a_signed_token_that_names_no_user_is_401(api, user, sub):
    """Signed with this server's key, yet with no subject, or one that isn't a user id: 401, never a 500."""
    claims = {key: value for key, value in _claims_of(user).items() if key != "sub" or sub != "missing"}
    if sub != "missing":
        claims["sub"] = sub
    token = by_hand(claims, settings.jwt_secret_key)
    assert await _me(api, token) == 401
    clear_tenant_id()
    ticket = await api.post("/api/auth/ws-ticket", headers={"Authorization": f"Bearer {token}"})
    assert ticket.status_code == 401
    assert ticket.json()["detail"] == "Invalid or expired token"


async def test_get_current_user_refuses_a_token_with_no_subject(user):
    claims = {key: value for key, value in _claims_of(user).items() if key != "sub"}
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials=by_hand(claims, settings.jwt_secret_key))
    with pytest.raises(HTTPException) as refused:
        await get_current_user(credentials=credentials, x_api_key=None)
    assert refused.value.status_code == 401


async def test_a_ticket_still_comes_with_a_good_token(api, user):
    clear_tenant_id()
    resp = await api.post(
        "/api/auth/ws-ticket", headers={"Authorization": f"Bearer {by_hand(_claims_of(user), settings.jwt_secret_key)}"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["ticket"]


# --- Which PyJWT may be installed ----------------------------------------------------------------


def _pyjwt_specifiers() -> dict:
    """Where the backend lists PyJWT -> the versions that list allows."""
    backend = Path(__file__).resolve().parents[1]
    listed = {
        # The quoted entries of pyproject's lists; tomllib would need Python 3.11.
        "pyproject.toml": re.findall(r'^\s*"([^"]+)",?\s*$', (backend / "pyproject.toml").read_text(), re.M),
        "requirements.in": [
            line.split("#")[0].strip() for line in (backend / "requirements.in").read_text().splitlines()
        ],
    }
    found = {}
    for source, lines in listed.items():
        for line in lines:
            if line.lower().startswith("pyjwt"):
                found[source] = Requirement(line).specifier
    return found


def test_no_pyjwt_release_with_an_advisory_can_be_installed():
    """Releases up to 2.14.0 have published advisories (algorithm confusion, empty HMAC keys, claim checks
    skipped), so both lists keep them out, not only the lock."""
    specifiers = _pyjwt_specifiers()
    assert set(specifiers) == {"pyproject.toml", "requirements.in"}
    for source, specifier in specifiers.items():
        assert not specifier.contains("2.14.0"), f"{source} allows PyJWT 2.14.0: {specifier}"
        assert specifier.contains(jwt.__version__), f"{source} leaves out the locked PyJWT: {specifier}"
