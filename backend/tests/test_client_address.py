"""The client-address module's own name lookups (middleware/client_address.py), through the sign-up route.

A proxy named in TRUSTED_PROXIES is trusted at the addresses its name resolves to. The system resolver is
replaced here by one that answers, fails or hangs as each test needs; the clock by one each test moves.
"""

from __future__ import annotations

import asyncio
import socket
import time

import pytest

from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.middleware import client_address
from tests.test_signup_limit_per_client import LIMIT, PROXY, _five_then_429, _peer, _signup


@pytest.fixture
async def signup_on(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "signup_enabled", True)
    await auth_storage.initialize(storage.db)


@pytest.fixture(autouse=True)
def fresh_lookups():
    client_address.trusted_proxies.cache_clear()
    client_address._lookups.clear()
    yield
    client_address.trusted_proxies.cache_clear()
    client_address._lookups.clear()


class _Resolver:
    """Stands in for the system resolver: the addresses a name has now, or a lookup that fails or hangs."""

    def __init__(self, address: str | None = None, *, hangs: bool = False) -> None:
        self.address, self.hangs, self.calls = address, hangs, 0

    async def __call__(self, name: str) -> list:
        self.calls += 1
        if self.hangs:
            await asyncio.Event().wait()
        if self.address is None:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (self.address, 0))]


async def test_a_proxy_named_by_a_name_is_trusted_at_its_address(signup_on, monkeypatch):
    monkeypatch.setattr(settings, "trusted_proxies", "frontend")
    monkeypatch.setattr(client_address, "_getaddrinfo", _Resolver(PROXY))
    async with _peer(PROXY) as http:
        codes = [await _signup(http, f"198.51.100.{i}") for i in range(LIMIT + 1)]

    assert codes == [201] * (LIMIT + 1)  # six clients, one attempt each


async def test_a_name_that_doesnt_resolve_is_trusted_nowhere(signup_on, monkeypatch):
    monkeypatch.setattr(settings, "trusted_proxies", "frontend")
    monkeypatch.setattr(client_address, "_getaddrinfo", _Resolver(None))
    async with _peer(PROXY) as http:
        codes = [await _signup(http, f"198.51.100.{i}") for i in range(LIMIT + 1)]

    assert _five_then_429(codes)


async def test_a_lookup_that_hangs_costs_about_a_second_once_and_trusts_nobody(signup_on, monkeypatch):
    resolver = _Resolver(PROXY, hangs=True)
    monkeypatch.setattr(settings, "trusted_proxies", "frontend")
    monkeypatch.setattr(client_address, "_getaddrinfo", resolver)
    async with _peer(PROXY) as http:
        took, codes = [], []
        for i in range(LIMIT + 1):
            started = time.monotonic()
            codes.append(await _signup(http, f"198.51.100.{i}"))
            took.append(time.monotonic() - started)

    assert _five_then_429(codes)
    assert 0.9 < took[0] < 2.5
    assert max(took[1:]) < 0.9  # the failure is kept: nobody waits again for 10 s
    assert resolver.calls == 1  # and the hung lookup isn't started again


async def test_a_proxy_that_moves_is_trusted_at_its_new_address_within_10_seconds(signup_on, monkeypatch):
    moved = "172.30.0.9"
    resolver = _Resolver(PROXY)
    clock = [1000.0]
    monkeypatch.setattr(settings, "trusted_proxies", "frontend")
    monkeypatch.setattr(client_address, "_getaddrinfo", resolver)
    monkeypatch.setattr(client_address, "_clock", lambda: clock[0])
    async with _peer(PROXY) as http:
        assert await _signup(http, "192.0.2.70") == 201
    resolver.address = moved
    clock[0] += 5
    async with _peer(moved) as http:
        # Still the old answer: the new address isn't trusted yet, so these count under the peer.
        held = [await _signup(http, f"198.51.100.{i}") for i in range(LIMIT)]
        clock[0] += 6
        # Past 10 s: looked up again, and the client is counted, not the moved proxy.
        after = await _signup(http, "192.0.2.71")

    assert held == [201] * LIMIT and after == 201
    assert resolver.calls == 2
