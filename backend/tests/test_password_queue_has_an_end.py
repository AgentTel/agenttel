"""Only so many requests wait for a password to be hashed or checked; one more is asked to come back.

Each is a quarter of a second or more of CPU, and anyone can send a sign-in. With no end to the queue, a flood
of them kept every request in memory until the server ran out of it.
"""

from __future__ import annotations

import asyncio
import threading
import uuid

import pytest

from agenttel_server.api import auth as auth_api
from agenttel_server.auth import dependencies, login_failures
from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import Role, UserCreate
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.data.storage import storage

PASSWORD = "a-test-password-1"
PLACES = 5  # one more than there are threads, so one request waits for a thread


@pytest.fixture
async def auth_on(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "signup_enabled", True)
    monkeypatch.setattr(dependencies, "MAX_PASSWORD_REQUESTS", PLACES)
    # Every test request comes from one address, which gets only so many checks at once of its own
    monkeypatch.setattr(login_failures, "CLIENT_CHECKS", PLACES + 2)
    await auth_storage.initialize(storage.db)


@pytest.fixture
async def admin(auth_on) -> tuple[str, dict[str, str]]:
    """The username of a new admin whose password is PASSWORD, and headers signed in as them."""
    name = f"u{uuid.uuid4().hex[:10]}"
    user = await auth_storage.create_user(UserCreate(
        username=name, password=PASSWORD, email=f"{name}@test.local", role=Role.ADMIN, tenant_id=f"team-{name}",
    ))
    token = JWTManager(settings.jwt_secret_key).create_access_token(user.id, name, "admin", user.tenant_id)
    return name, {"Authorization": f"Bearer {token}"}


def _sign_in(client, username: str, password: str = PASSWORD):
    return client.post("/api/auth/login", json={"username": username, "password": password})


@pytest.fixture
async def queue_full(client, admin, monkeypatch):
    """Every place and every thread taken by a sign-in that can't end before the test does. It comes after
    ``admin``, whose own password needs a thread."""
    finish = threading.Event()

    def held(*_) -> bool:
        assert finish.wait(20)
        return False

    monkeypatch.setattr(JWTManager, "verify_password", staticmethod(held))
    waiting = [asyncio.create_task(_sign_in(client, "nobody")) for _ in range(PLACES)]
    while dependencies._password_requests < PLACES:
        await asyncio.sleep(0.01)
    yield
    finish.set()
    assert [answer.status_code for answer in await asyncio.gather(*waiting)] == [401] * PLACES
    assert dependencies._password_requests == 0


async def test_a_sign_in_over_the_limit_is_refused_the_same_whoever_it_names(client, admin, queue_full, monkeypatch):
    username, _ = admin
    checked: list[str] = []
    real = JWTManager.verify_password_in_thread

    async def check(password: str, hashed: str) -> bool:
        checked.append(password)
        return await real(password, hashed)

    monkeypatch.setattr(JWTManager, "verify_password_in_thread", staticmethod(check))
    known, nobody = await _sign_in(client, username), await _sign_in(client, f"nobody-{uuid.uuid4().hex}")

    assert (known.status_code, known.json()["detail"]) == (503, dependencies.PASSWORDS_BUSY)
    assert (nobody.status_code, nobody.content) == (known.status_code, known.content)
    assert known.headers["retry-after"] == nobody.headers["retry-after"] == "5"
    # Neither got as far as a password check, and neither counts as a try (auth/login_failures.py)
    assert checked == []
    assert list(login_failures._accounts) == [login_failures._account_key("name:nobody")]  # the sign-ins holding every place


async def test_every_route_that_hashes_a_password_is_refused(client, admin, queue_full):
    _, headers = admin
    name = f"u{uuid.uuid4().hex[:10]}"
    user = {"username": name, "email": f"{name}@test.local"}
    answers = [
        await client.post("/api/auth/signup", json={
            "name": "Jane Smith", "email": f"{name}@example.com", "password": PASSWORD, "company_name": f"Payments {name}",
        }),
        await client.post("/api/auth/register", headers=headers, json={**user, "password": PASSWORD}),
        await client.post("/api/team/users", headers=headers, json=user),
        await client.post(
            "/api/auth/password", headers=headers, json={"current_password": PASSWORD, "new_password": "another-password-2"},
        ),
    ]

    assert [answer.status_code for answer in answers] == [503] * 4
    assert auth_api._signup_attempts == {}  # the sign-up refused isn't one of the client's five
    assert (await client.get("/api/auth/me", headers=headers)).status_code == 200  # everything else is served


async def test_a_place_is_free_again_once_a_sign_in_ends(client, admin):
    username, _ = admin
    codes = [(await _sign_in(client, username, password)).status_code for password in [PASSWORD, "wrong"] * PLACES]

    assert codes == [200, 401] * PLACES


async def test_a_sign_in_that_is_cancelled_frees_its_place(client, auth_on, monkeypatch):
    started, finish = asyncio.Event(), asyncio.Event()

    async def never(*_):
        started.set()
        await finish.wait()

    monkeypatch.setattr(JWTManager, "verify_password_in_thread", staticmethod(never))
    signing_in = asyncio.create_task(_sign_in(client, "nobody"))
    await started.wait()
    assert dependencies._password_requests == 1
    signing_in.cancel()
    await asyncio.gather(signing_in, return_exceptions=True)

    assert dependencies._password_requests == 0
