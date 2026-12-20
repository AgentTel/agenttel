"""Hashing and checking a password leaves the event loop running, so one sign-in doesn't hold up every other request.

A hash takes a quarter of a second or more, and the server answers everyone from one event loop. Each test
puts a wait inside the hash that only a turn of the loop ends, so it says whether the loop ran and not how
long anything took: a slow machine makes it slower, not wrong.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import uuid

import pytest

from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import Role, UserCreate
from agenttel_server.auth.storage import AuthStorage, auth_storage
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.platform.storage.postgres import PostgresStorage

PASSWORD = "a-test-password-1"
LOOP_GETS_SECONDS = 10.0  # for one turn; only a loop that can't run takes it all


@pytest.fixture
async def auth_on(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "signup_enabled", True)
    await auth_storage.initialize(storage.db)


@pytest.fixture
def loop_ran(monkeypatch):
    """Starts watching, and gives the list it fills: for each password hashed or checked, which it was and
    whether the event loop had a turn before it ended. Call it inside the test, once its users are made."""

    def watch() -> list[tuple[str, bool]]:
        loop, seen = asyncio.get_running_loop(), []

        def watched(name: str):
            real = getattr(JWTManager, name)

            def run(*args):
                turn = threading.Event()
                loop.call_soon_threadsafe(turn.set)
                seen.append((name, turn.wait(LOOP_GETS_SECONDS)))
                return real(*args)

            monkeypatch.setattr(JWTManager, name, staticmethod(run))

        watched("hash_password")
        watched("verify_password")
        return seen

    return watch


async def _admin() -> tuple[str, dict[str, str]]:
    """The username of a new admin whose password is PASSWORD, and headers signed in as them."""
    name = f"u{uuid.uuid4().hex[:10]}"
    user = await auth_storage.create_user(UserCreate(
        username=name, password=PASSWORD, email=f"{name}@test.local", role=Role.ADMIN, tenant_id=f"team-{name}",
    ))
    token = JWTManager(settings.jwt_secret_key).create_access_token(user.id, name, "admin", user.tenant_id)
    return name, {"Authorization": f"Bearer {token}"}


async def test_signing_up(client, auth_on, loop_ran):
    seen = loop_ran()
    unique = uuid.uuid4().hex[:10]
    answer = await client.post("/api/auth/signup", json={
        "name": "Jane Smith", "email": f"jane.{unique}@example.com", "password": PASSWORD, "company_name": f"Payments {unique}",
    })

    assert answer.status_code == 201
    assert seen == [("hash_password", True)]


@pytest.mark.parametrize(("who", "password", "status"), [
    ("known", PASSWORD, 200),
    ("known", "not-the-password", 401),
    ("nobody", PASSWORD, 401),
])
async def test_signing_in(client, auth_on, loop_ran, who, password, status):
    username, _ = await _admin()
    seen = loop_ran()
    answer = await client.post("/api/auth/login", json={
        "username": username if who == "known" else f"nobody-{uuid.uuid4().hex[:10]}", "password": password,
    })

    assert answer.status_code == status
    assert seen == [("verify_password", True)]


async def test_changing_a_password(client, auth_on, loop_ran):
    username, headers = await _admin()
    seen = loop_ran()
    answer = await client.post(
        "/api/auth/password", headers=headers, json={"current_password": PASSWORD, "new_password": "another-password-2"},
    )

    assert answer.status_code == 200
    assert seen == [("verify_password", True), ("hash_password", True)]
    signing_in = await client.post("/api/auth/login", json={"username": username, "password": "another-password-2"})
    assert signing_in.status_code == 200


@pytest.mark.parametrize("route", ["/api/team/users", "/api/auth/register"])
async def test_adding_a_user(client, auth_on, loop_ran, route):
    _, headers = await _admin()
    seen = loop_ran()
    name = f"u{uuid.uuid4().hex[:10]}"
    body = {"username": name, "email": f"{name}@test.local"}
    if route == "/api/auth/register":
        body["password"] = PASSWORD
    answer = await client.post(route, headers=headers, json=body)

    assert answer.status_code == 201, answer.text
    assert seen == [("hash_password", True)]


async def test_making_the_first_admin(fresh_database_url, loop_ran):
    worker = PostgresStorage(fresh_database_url, min_size=1, max_size=2)
    await worker.initialize()
    try:
        seen = loop_ran()
        await AuthStorage().initialize(worker.db)
    finally:
        await worker.close()

    assert seen == [("hash_password", True)]


def test_a_server_that_stops_during_a_hash_leaves_the_next_one_working(monkeypatch, caplog):
    """Two runs of an event loop in one process, the first ending while a password is being hashed."""
    started, finish = threading.Event(), threading.Event()

    def slow(password: str) -> str:
        started.set()
        assert finish.wait(LOOP_GETS_SECONDS)
        return "made too late"

    async def stopped_during_a_hash() -> None:
        hashing = asyncio.create_task(JWTManager.hash_password_in_thread("any"))
        while not started.is_set():
            await asyncio.sleep(0.01)
        hashing.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await hashing
        assert hashing.cancelled()

    async def hash_and_check() -> bool:
        return await JWTManager.verify_password_in_thread("any", await JWTManager.hash_password_in_thread("any"))

    with caplog.at_level(logging.ERROR, logger="asyncio"):
        with monkeypatch.context() as patched:
            patched.setattr(JWTManager, "hash_password", staticmethod(slow))
            asyncio.run(stopped_during_a_hash())  # ends while the thread still runs
        finish.set()
        assert asyncio.run(hash_and_check()) is True

    assert [r.getMessage() for r in caplog.records if r.name == "asyncio"] == []
