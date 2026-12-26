"""Signing in with an email or a username: the user with that username, else the one with that email.

Sign-up makes the username from the email and never shows it, so the email is what people
remember. A username always wins, an email matches ignoring capitals and the spaces around it,
and every refusal reads, and costs, what a wrong password does. For that lookup to find one user,
no two users have one email under different capitals, and no user's email is another's username.
"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

from agenttel_server.api import auth as auth_api
from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import Role, UserCreate
from agenttel_server.auth.storage import (
    AuthStorage,
    EmailTakenError,
    UsernameTakenError,
    auth_storage,
)
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.platform.storage.connection import _TransactionWrapper
from agenttel_server.platform.storage.postgres import USERS_EMAIL_INDEX

PASSWORD = "a-test-password-1"
REFUSED = (401, "Invalid username or password")
BACKEND = Path(__file__).resolve().parents[1]


@pytest.fixture
async def auth_on(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    await auth_storage.initialize(storage.db)


def _unique() -> str:
    return uuid.uuid4().hex[:10]


async def _user(*, email: str | None = None, username: str | None = None, password: str = PASSWORD,
                tenant: str = "default", role: Role = Role.VIEWER, from_before: bool = False):
    """A user. ``from_before``: made as before usernames refused an @, which an older install can hold."""
    name = username or f"u{_unique()}"
    fields = {"username": name, "password": password, "email": email or f"{name}@test.local", "role": role,
              "tenant_id": tenant}
    return await auth_storage.create_user(UserCreate.model_construct(**fields) if from_before else UserCreate(**fields))


async def _admin_of_another_team() -> dict[str, str]:
    """Headers for the admin of a team of their own, as anyone who signs up is."""
    tenant = f"team-{_unique()}"
    admin = await _user(tenant=tenant, role=Role.ADMIN)
    token = JWTManager(settings.jwt_secret_key).create_access_token(admin.id, admin.username, "admin", tenant)
    return {"Authorization": f"Bearer {token}"}


async def _login(client, typed: str, password: str = PASSWORD):
    return await client.post("/api/auth/login", json={"username": typed, "password": password})


def _claims(resp) -> dict:
    claims = JWTManager(settings.jwt_secret_key).verify_token(resp.json()["access_token"])
    return {k: claims[k] for k in ("sub", "username", "role", "tid")}


def _outcome(resp) -> tuple[int, str]:
    """(status, who signed in) for a sign-in, (status, detail) for a refusal."""
    if resp.status_code == 200:
        return 200, _claims(resp)["sub"]
    return resp.status_code, resp.json()["detail"]


async def test_a_username_signs_in_as_before(client, auth_on):
    user = await _user()
    assert _outcome(await _login(client, user.username)) == (200, user.id)
    assert _outcome(await _login(client, user.username, "not-the-password")) == REFUSED
    # Spaces around a username aren't dropped: the username path matches exactly, as before
    assert _outcome(await _login(client, f" {user.username}")) == REFUSED


@pytest.mark.parametrize("typed", [
    str, str.lower, str.upper, lambda e: f"  {e} ", lambda e: f"{e}\t",
], ids=["as-stored", "lower-case", "upper-case", "spaces-around", "tab-after"])
async def test_an_email_signs_in_whatever_its_capitals(client, auth_on, typed):
    user = await _user(email=f"Jane.{_unique()}@Example.test")
    assert _outcome(await _login(client, typed(user.email))) == (200, user.id)


async def test_an_email_signs_in_as_the_user_not_as_what_was_typed(client, auth_on):
    """The token names the user (their username, role and team), whichever was typed."""
    tenant = f"team-{_unique()}"
    user = await _user(email=f"Jane.{_unique()}@Example.test", tenant=tenant, role=Role.OPERATOR)

    by_name, by_email = await _login(client, user.username), await _login(client, user.email.upper())

    assert _claims(by_email) == _claims(by_name) == {
        "sub": user.id, "username": user.username, "role": "operator", "tid": tenant,
    }


@pytest.mark.parametrize("typed", ["unknown", "%", "_"], ids=["unknown-email", "wildcard-percent", "wildcard-underscore"])
async def test_an_unknown_email_is_refused_as_a_wrong_password_is(client, auth_on, typed):
    user = await _user(email=f"known.{_unique()}@x.test")
    value = f"nobody.{_unique()}@x.test" if typed == "unknown" else typed

    assert _outcome(await _login(client, value)) == REFUSED
    assert _outcome(await _login(client, user.email, "not-the-password")) == REFUSED
    assert _outcome(await _login(client, user.username, "not-the-password")) == REFUSED


async def test_a_deactivated_user_is_refused_by_email_as_by_username(client, auth_on):
    user = await _user(email=f"gone.{_unique()}@x.test")
    assert await auth_storage.deactivate_user(user.id, user.tenant_id)

    by_name = _outcome(await _login(client, user.username))
    assert by_name[0] == 401
    assert _outcome(await _login(client, user.email)) == by_name
    assert _outcome(await _login(client, user.email, "not-the-password")) == REFUSED


async def test_a_suspended_team_is_refused_by_email_as_by_username(client, auth_on):
    """A suspended team's sign-in is refused on either path, with the same answer."""
    tenant = f"t-{_unique()}"
    await storage.save_tenant(tenant_id=tenant, name=tenant, slug=tenant, created_at="2026-11-14T00:00:00+00:00")
    await storage.db.execute("UPDATE tenants SET is_active = 0 WHERE id = ?", (tenant,))
    await storage.db.commit()
    user = await _user(email=f"held.{_unique()}@x.test", tenant=tenant)

    by_name, by_email = await _login(client, user.username), await _login(client, user.email)

    assert (by_name.status_code, by_email.status_code) == (403, 403)
    assert by_email.json() == by_name.json()


@pytest.mark.parametrize("case", ["unknown-name", "unknown-email", "wrong-password-by-email", "wrong-password-by-name"])
async def test_every_refusal_checks_one_password_at_full_cost(client, auth_on, monkeypatch, case):
    """No user found costs a bcrypt check as a wrong password does, so the time taken doesn't tell them apart."""
    known = await _user(email=f"k.{_unique()}@x.test")
    typed = {
        "unknown-name": f"nobody-{_unique()}",
        "unknown-email": f"nobody.{_unique()}@x.test",
        "wrong-password-by-email": known.email,
        "wrong-password-by-name": known.username,
    }[case]

    checked = _spy_on_password_checks(monkeypatch)
    password = "not-the-password" if case.startswith("wrong-password") else PASSWORD
    assert _outcome(await _login(client, typed, password)) == REFUSED
    _assert_one_full_cost_check(checked)


@pytest.mark.parametrize("typed", ["username", "email", "nobody"])
async def test_every_name_costs_one_query(client, auth_on, monkeypatch, typed):
    """A username isn't one query faster than an email or a name nobody has."""
    user = await _user(email=f"q.{_unique()}@x.test")
    real, queries = auth_storage.db, []

    class Counting:
        def __getattr__(self, name):
            return getattr(real, name)

        def execute(self, sql, params=None):
            queries.append(sql)
            return real.execute(sql, params)

    monkeypatch.setattr(auth_storage, "_db", Counting())
    value = {"username": user.username, "email": user.email, "nobody": f"nobody.{_unique()}@x.test"}[typed]
    await _login(client, value, "not-the-password")
    assert len(queries) == 1


def _spy_on_password_checks(monkeypatch) -> list[str]:
    checked: list[str] = []
    real = JWTManager.verify_password

    def spy(password: str, hashed: str) -> bool:
        checked.append(hashed)
        return real(password, hashed)

    monkeypatch.setattr(JWTManager, "verify_password", staticmethod(spy))
    return checked


def _assert_one_full_cost_check(checked: list[str]) -> None:
    assert len(checked) == 1
    cost = JWTManager.hash_password("any")[:7]  # "$2b$12$": the scheme and cost every password gets
    assert checked[0][:7] == cost


async def test_a_name_longer_than_an_email_can_be_is_refused_before_any_lookup(client, auth_on):
    """Each sign-in lowercases what was typed; 254 characters is the longest email (and a username is at most 50)."""
    longest = f"{'a' * 64}@{'b' * 189}"
    assert len(longest) == 254
    assert _outcome(await _login(client, longest)) == REFUSED
    assert (await _login(client, longest + "c")).status_code == 422


# No user's email may be another's username, ignoring capitals: the username would win, and the
# email's owner couldn't sign in with it. Another team's admin is anyone who signs up.

@pytest.mark.parametrize("route", ["team", "register"])
@pytest.mark.parametrize("as_typed", [str, str.upper], ids=["as-stored", "other-capitals"])
async def test_a_username_that_is_another_users_email_is_refused(client, auth_on, route, as_typed):
    victim = await _user(email=f"jane.{_unique()}@corp.test")
    headers = await _admin_of_another_team()
    username = as_typed(victim.email)

    if route == "team":
        resp = await client.post("/api/team/users", headers=headers, json={"username": username, "email": f"x{_unique()}@evil.test"})
    else:
        resp = await client.post("/api/auth/register", headers=headers, json={
            "username": username, "password": "another-password-1", "email": f"x{_unique()}@evil.test",
        })

    assert resp.status_code == 422  # a username has no @ (an email is the only thing that does)
    assert _outcome(await _login(client, victim.email)) == (200, victim.id)


@pytest.mark.parametrize("route", ["team", "register", "model"])
async def test_a_username_with_an_at_sign_is_refused(client, auth_on, route):
    """With no @ in a username, a name with one is only ever an email, matched ignoring capitals, and one
    without only a username, matched as typed: the rule failed sign-ins are counted by for a name nobody
    has (auth/login_failures.account_subject), so the counts can't tell "Ops@Team" from "ops@team"."""
    username = f"Ops.{_unique()}@Team"
    if route == "model":
        with pytest.raises(ValueError, match="@"):
            UserCreate(username=username, password=PASSWORD, email=f"x{_unique()}@corp.test")
        return
    headers = await _admin_of_another_team()
    if route == "team":
        resp = await client.post("/api/team/users", headers=headers, json={"username": username, "email": f"x{_unique()}@corp.test"})
    else:
        resp = await client.post("/api/auth/register", headers=headers, json={
            "username": username, "password": "another-password-1", "email": f"x{_unique()}@corp.test",
        })
    assert resp.status_code == 422


async def test_an_email_that_is_another_users_username_is_refused(auth_on):
    owner = await _user(username=f"ops.{_unique()}@corp.test", email=f"o{_unique()}@corp.test", from_before=True)
    with pytest.raises(EmailTakenError):
        await _user(email=owner.username.upper())
    with pytest.raises(ValueError, match="pattern"):  # an @: refused before storage is asked
        await _user(username=owner.email.upper())
    with pytest.raises(UsernameTakenError):  # and storage refuses it too, should one get that far
        await _user(username=owner.email.upper(), from_before=True)


# No two users may have one email under different capitals: the lookup would refuse both.

@pytest.mark.parametrize("route", ["team", "register"])
@pytest.mark.parametrize("variant", [str.upper, str.title], ids=["upper-case", "title-case"])
async def test_an_email_another_user_has_under_other_capitals_is_refused(client, auth_on, route, variant):
    victim = await _user(email=f"jane.{_unique()}@corp.test")
    headers = await _admin_of_another_team()
    email = variant(victim.email)

    if route == "team":
        resp = await client.post("/api/team/users", headers=headers, json={"username": f"z{_unique()}", "email": email})
    else:
        resp = await client.post("/api/auth/register", headers=headers, json={
            "username": f"z{_unique()}", "password": "another-password-1", "email": email,
        })

    assert resp.status_code == 409
    assert _outcome(await _login(client, victim.email)) == (200, victim.id)


async def test_an_email_postgres_lowers_to_another_is_refused(auth_on):
    """Capitals are Postgres's lower(), which the lookup uses: the Kelvin sign is a K to it."""
    async with storage.db.execute("SELECT lower(?) = 'k'", ("K",)) as cur:
        if not (await cur.fetchone())[0]:
            pytest.skip("this database's lower() leaves the Kelvin sign as it is")
    local = f"kate.{_unique()}"
    victim = await _user(email=f"{local}@corp.test")

    with pytest.raises(EmailTakenError):
        await _user(email=f"K{local[1:]}@corp.test")
    assert (await auth_storage.get_user_signing_in(victim.email))[0].id == victim.id


async def test_the_index_makes_one_email_per_user_whatever_adds_it(auth_on):
    """A row added past the checks (by hand, say) meets the unique index on lower(email)."""
    victim = await _user(email=f"jane.{_unique()}@corp.test")
    with pytest.raises(Exception) as raised:
        await storage.db.execute(
            "INSERT INTO users (id, username, email, password_hash, role, tenant_id, is_active, created_at) "
            "VALUES (?, ?, ?, 'x', 'viewer', 'default', 1, '2026-11-14')",
            (f"id-{_unique()}", f"u{_unique()}", victim.email.upper()),
        )
    assert "uq_users_email_lower" in str(raised.value)


# A database from before: two users with one email under different capitals, and a username that
# is another user's email. Its own schema, in a transaction rolled back at the end: nothing stays.

_USERS_BEFORE = """
CREATE TABLE users (
    id TEXT PRIMARY KEY,
    username TEXT UNIQUE NOT NULL,
    email TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'viewer',
    tenant_id TEXT NOT NULL DEFAULT 'default',
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
)
"""


@pytest.fixture
async def database_from_before(monkeypatch):
    """(AuthStorage over it, the users in it). Sign-in reads it too, while the test runs."""
    shared = f"dup.{_unique()}@x.test"
    users = {
        "lower": ("lower-" + _unique(), shared),
        "upper": ("upper-" + _unique(), shared.upper()),
        "by-name": (f"both.{_unique()}@x.test", f"n{_unique()}@x.test"),
    }
    users["by-email"] = ("email-" + _unique(), users["by-name"][0].upper())
    pool = storage.db.pool
    async with pool.acquire() as conn:
        tx = conn.transaction()
        await tx.start()
        try:
            schema = f"before_{_unique()}"
            await conn.execute(f"CREATE SCHEMA {schema}")
            await conn.execute(f"SET LOCAL search_path TO {schema}")
            await conn.execute(_USERS_BEFORE)
            for key, (username, email) in users.items():
                await conn.execute(
                    "INSERT INTO users (id, username, email, password_hash, role, tenant_id, is_active, created_at) "
                    "VALUES ($1, $2, $3, $4, 'viewer', 'default', 1, '2026-11-14')",
                    key, username, email, JWTManager.hash_password(f"{key}-password"),
                )
            await conn.execute(USERS_EMAIL_INDEX)
            # Startup adds this column to such a table too, so its rows read as today's do
            await conn.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS token_version INTEGER NOT NULL DEFAULT 0")
            indexes = {r["indexname"] for r in await conn.fetch("SELECT indexname FROM pg_indexes WHERE schemaname = $1", schema)}
            before = AuthStorage(_TransactionWrapper(conn))
            monkeypatch.setattr(auth_api, "auth_storage", before)
            yield before, users, indexes
        finally:
            await tx.rollback()


async def test_a_database_with_one_email_twice_gets_a_plain_index(database_from_before):
    _, _, indexes = database_from_before
    assert "idx_users_email_lower" in indexes
    assert "uq_users_email_lower" not in indexes


async def test_an_email_two_users_have_signs_in_neither(client, auth_on, database_from_before, monkeypatch):
    before, users, _ = database_from_before
    shared = users["lower"][1]

    for typed in (shared, shared.upper(), shared.title()):
        assert await before.get_user_signing_in(typed) is None, typed
        for key in ("lower", "upper"):
            assert _outcome(await _login(client, typed, f"{key}-password")) == REFUSED

    # Refused at the cost of a wrong password too
    checked = _spy_on_password_checks(monkeypatch)
    assert _outcome(await _login(client, shared, "lower-password")) == REFUSED
    _assert_one_full_cost_check(checked)


async def test_a_username_wins_over_an_email(client, auth_on, database_from_before):
    _, users, _ = database_from_before
    name = users["by-name"][0]

    assert _outcome(await _login(client, name, "by-name-password")) == (200, "by-name")
    # The username matched, so the email's user is never tried: its password signs nobody in
    assert _outcome(await _login(client, name, "by-email-password")) == REFUSED
    # Typed as the email's owner has it, it isn't that username
    assert _outcome(await _login(client, name.upper(), "by-email-password")) == (200, "by-email")


def test_the_migration_runs_the_same_block_as_the_bootstrap():
    config = Config(str(BACKEND / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND / "alembic"))
    migration = ScriptDirectory.from_config(config).get_revision("015").module
    assert migration.USERS_EMAIL_INDEX == USERS_EMAIL_INDEX
