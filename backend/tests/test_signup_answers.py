"""What sign-up answers when the server says no. The form shows these sentences as they are.

A new team and its admin are made in one transaction, under a lock every user creation takes:
a refusal leaves no team behind, and two sign-ups at once can't both pass the checks.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from collections import defaultdict

import pytest

from agenttel_server.api import auth as auth_api
from agenttel_server.auth import storage as auth_storage_module
from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.data.storage import storage

EMAIL_HAS_AN_ACCOUNT = "That email already has an account. Sign in instead."
TEAM_NAME_TAKEN = "That team name is taken. Pick another."
TOO_MANY_ATTEMPTS = "Too many sign-up attempts. Try again later."


@pytest.fixture
async def signup_on(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "signup_enabled", True)
    monkeypatch.setattr(auth_api, "_signup_attempts", defaultdict(list))
    await auth_storage.initialize(storage.db)


def _unique() -> str:
    return uuid.uuid4().hex[:10]


async def _signup(client, *, email: str | None = None, team: str | None = None, name: str = "Jane Smith"):
    return await client.post("/api/auth/signup", json={
        "name": name, "email": email or f"jane.{_unique()}@example.com",
        "password": "a-long-enough-password", "company_name": team or f"Payments {_unique()}",
    })


def _slug(team: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", team.lower()).strip("-")


async def _slugs() -> set[str]:
    return {t["slug"] for t in await storage.list_tenants()}


def _claims(resp) -> dict:
    return JWTManager(settings.jwt_secret_key).verify_token(resp.json()["access_token"])


def _answer(resp) -> tuple[int, str | None]:
    return resp.status_code, resp.json().get("detail")


@pytest.mark.parametrize("again", [str, str.upper], ids=["same-case", "other-case"])
async def test_an_email_that_has_an_account(client, signup_on, again):
    email = f"jane.{_unique()}@example.com"
    assert (await _signup(client, email=email)).status_code == 201

    team = f"Payments {_unique()}"
    answer = await _signup(client, email=again(email), team=team)

    assert answer.status_code == 409
    assert answer.json() == {"detail": EMAIL_HAS_AN_ACCOUNT}
    assert _slug(team) not in await _slugs()  # no team made for an account that isn't


async def test_someone_signing_up_again_hears_about_their_email_not_their_team(client, signup_on):
    email, team = f"jane.{_unique()}@example.com", f"Payments {_unique()}"
    assert (await _signup(client, email=email, team=team)).status_code == 201

    answer = await _signup(client, email=email, team=team)

    assert (answer.status_code, answer.json()) == (409, {"detail": EMAIL_HAS_AN_ACCOUNT})


async def test_a_team_name_that_is_taken(client, signup_on):
    team = f"Payments {_unique()}"
    assert (await _signup(client, team=team)).status_code == 201

    email = f"jane.{_unique()}@example.com"
    answer = await _signup(client, email=email, team=team.upper())

    assert answer.status_code == 409
    assert answer.json() == {"detail": TEAM_NAME_TAKEN}
    # Nobody was made either: the same email with a free team name signs up
    assert (await _signup(client, email=email)).status_code == 201


async def test_too_many_sign_up_attempts(client, signup_on, monkeypatch):
    monkeypatch.setattr(auth_api, "_SIGNUP_MAX_PER_HOUR", 2)
    for _ in range(2):
        assert (await _signup(client)).status_code == 201

    answer = await _signup(client)

    assert answer.status_code == 429
    assert answer.json() == {"detail": TOO_MANY_ATTEMPTS}


@pytest.mark.parametrize("team", ["支付团队", "チーム", "!!", "  ", "\U0001F600\U0001F600"])
async def test_a_team_name_with_no_letter_a_to_z_is_never_taken_by_another(client, signup_on, team):
    """Each such name made the empty slug, so every one after the first read as taken."""
    first, second = await _signup(client, team=team), await _signup(client, team=team)

    assert (first.status_code, second.status_code) == (201, 201)
    slugs = {t["slug"] for t in await storage.list_tenants() if t["id"] in {_claims(first)["tid"], _claims(second)["tid"]}}
    assert len(slugs) == 2
    assert all(re.fullmatch(r"team-[0-9a-f]{8}", s) for s in slugs)


@pytest.mark.parametrize(("name", "team", "status"), [
    ("J", "Payments", 422),
    ("Jane", "P", 422),
    ("  ", "  ", 201),  # nothing is trimmed
    ("\U0001F600\U0001F600", "\U0001F600\U0001F600", 201),  # code points, as the form counts them
])
async def test_names_are_held_to_two_characters_as_the_form_holds_them(client, signup_on, name, team, status):
    """The form holds Create account to this rule (Signup.tsx, longEnough): a change here must change it too."""
    resp = await _signup(client, name=name, team=team)
    assert resp.status_code == status


async def test_a_username_another_user_has_gets_a_suffix(client, signup_on):
    local = f"jane{_unique()}"
    first = await _signup(client, email=f"{local}@a.test")
    second = await _signup(client, email=f"{local}@b.test")

    assert (first.status_code, second.status_code) == (201, 201)
    assert _claims(first)["username"] == local
    assert re.fullmatch(rf"{local}-[0-9a-f]{{6}}", _claims(second)["username"])


async def test_two_sign_ups_at_once_with_one_email_make_one_account(client, signup_on):
    email = f"jane.{_unique()}@example.com"
    teams = [f"Payments {_unique()}", f"Checkout {_unique()}"]

    answers = await asyncio.gather(_signup(client, email=email, team=teams[0]), _signup(client, email=email.upper(), team=teams[1]))

    assert sorted(_answer(a) for a in answers) == [(201, None), (409, EMAIL_HAS_AN_ACCOUNT)]
    assert len({_slug(t) for t in teams} & await _slugs()) == 1  # the refused one left no team


async def test_two_sign_ups_at_once_with_one_team_name_make_one_team(client, signup_on):
    team = f"Payments {_unique()}"

    answers = await asyncio.gather(_signup(client, team=team), _signup(client, team=team))

    assert sorted(_answer(a) for a in answers) == [(201, None), (409, TEAM_NAME_TAKEN)]


async def test_two_sign_ups_at_once_that_make_one_username_both_get_an_account(client, signup_on):
    local = f"jane{_unique()}"

    answers = await asyncio.gather(_signup(client, email=f"{local}@a.test"), _signup(client, email=f"{local}@b.test"))

    assert [a.status_code for a in answers] == [201, 201]
    assert len({_claims(a)["username"] for a in answers}) == 2


@pytest.mark.parametrize("taken", ["email", "team", "username"])
async def test_a_constraint_that_fires_past_the_checks_gives_the_same_answer(client, signup_on, monkeypatch, taken):
    """A team added another way, or a row added by hand, can beat the checks: the unique constraint still says which."""
    local = f"jane{_unique()}"
    email, team = f"{local}@a.test", f"Payments {_unique()}"
    assert (await _signup(client, email=email, team=team)).status_code == 201

    async def found_nothing(*_args) -> bool:
        return False

    monkeypatch.setattr(auth_storage_module, "_found", found_nothing)
    again = {
        "email": dict(email=email),
        "team": dict(team=team),
        "username": dict(email=f"{local}@b.test"),
    }[taken]
    resp = await _signup(client, **again)

    if taken == "username":
        assert resp.status_code == 201  # tried again with a suffix
        assert _claims(resp)["username"] != local
    else:
        assert _answer(resp) == (409, EMAIL_HAS_AN_ACCOUNT if taken == "email" else TEAM_NAME_TAKEN)
