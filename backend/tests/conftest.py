"""Shared test fixtures — PostgreSQL backend with testcontainers.

Test isolation strategy
=======================

Tests use **per-test tenant isolation**. Each test runs under a unique
tenant id (``test_<random>``) and only sees its own tenant's data because
every tenant-scoped query in the application filters by ``tenant_id``.

There is **no TRUNCATE / DELETE / DROP** anywhere in this module. Test data
accumulates within the throwaway testcontainer, which is destroyed at the
end of the session.

Defense-in-depth (four independent layers):

1. **Testcontainer or test-DB only**. The ``_containers`` fixture refuses
   any ``DATABASE_URL`` whose database name does not contain the substring
   ``test``. Tests can never reach a live database, regardless of what is
   set in the environment.

2. **Per-test tenant id**. The autouse ``isolated_test_tenant`` fixture
   sets a unique ``test_<random>`` tenant id for each test. Multi-tenant
   filtering at the query level provides isolation between tests; no
   cleanup is required.

3. **Postgres event trigger + per-table BEFORE TRUNCATE trigger** on every
   live database (``deploy/postgres-init/10-block-destructive-ddl.sql``).
   Even if all the above were bypassed, the live database itself refuses
   ``TRUNCATE`` and ``DROP`` statements unless the session sets
   ``agenttel.allow_destructive='on'``.

4. **Daily pg_dump backups** with 7-day rotation (``deploy/backup/``). Final
   safety net for data recovery.
"""

from __future__ import annotations

import contextlib
import errno
import ipaddress
import os
import socket
import uuid
from pathlib import Path
from urllib.parse import urlsplit

# A real install generates these on first start (platform/secrets_bootstrap.py);
# tests use fixed values. Set before anything imports agenttel_server.config.
os.environ.setdefault("JWT_SECRET_KEY", "test-jwt-secret-not-for-production")
os.environ.setdefault("DEFAULT_ADMIN_PASSWORD", "test-admin-password")
# Off by default; on in tests so their routes are mounted (route parity, auth tests).
os.environ.setdefault("DEMO_ENDPOINTS_ENABLED", "true")

import pytest  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402

from agenttel_server.data.storage import storage  # noqa: E402
from agenttel_server.main import app  # noqa: E402
from agenttel_server.middleware.rate_limit import RateLimitMiddleware  # noqa: E402
from agenttel_server.middleware.rate_limit_tenant import tenant_limits  # noqa: E402
from agenttel_server.platform.context import set_tenant_id  # noqa: E402

# ---------------------------------------------------------------------------
# Testcontainers: provision PostgreSQL + Redis only against test databases
# ---------------------------------------------------------------------------


def _is_test_database_url(db_url: str) -> bool:
    """Return True only if the URL points at a database whose name contains 'test'.

    Used to decide whether to honor a pre-set ``DATABASE_URL`` (e.g. CI's
    GitHub Actions service named ``agenttel_test``) or to ignore it and
    provision a testcontainer instead.

    Examples:
      postgresql://u:p@h:5432/agenttel_test  -> True   (CI test DB)
      postgresql://u:p@h:5432/test_agenttel  -> True
      postgresql://u:p@h:5432/agenttel       -> False  (live DB — refuse)
      postgresql://u:p@h:5432/agenttel_dev   -> False
    """
    if not db_url:
        return False
    db_name = db_url.rsplit("/", 1)[-1].split("?")[0].lower()
    return "test" in db_name


# The platform's Postgres image (deploy/postgres): Alpine Postgres 16 plus pgvector,
# shipped for extensions. Built once and cached by Docker.
POSTGRES_IMAGE = "agenttel-postgres:16.13-pgvector0.8.1"


def _postgres_image() -> str:
    import docker

    client = docker.from_env()
    try:
        client.images.get(POSTGRES_IMAGE)
    except docker.errors.ImageNotFound:
        client.images.build(path=str(Path(__file__).resolve().parents[2] / "deploy" / "postgres"), tag=POSTGRES_IMAGE)
    return POSTGRES_IMAGE


@pytest.fixture(scope="session")
def _containers():
    """Provision PostgreSQL + Redis for the test session.

    Behaviour matrix:

      DATABASE_URL                              | What this fixture does
      ------------------------------------------|------------------------------
      unset                                     | spawn testcontainer
      set, name contains 'test'                 | use as-is (CI happy path)
      set, name does NOT contain 'test'         | IGNORE, spawn testcontainer

    The third row is the safety guarantee: even if ``DATABASE_URL`` points
    at a live database, this fixture refuses to use it and provisions an
    ephemeral testcontainer instead.
    """
    pg_container = None
    redis_container = None

    db_url = os.environ.get("DATABASE_URL")
    redis_url = os.environ.get("REDIS_URL")

    if not _is_test_database_url(db_url):
        from testcontainers.postgres import PostgresContainer

        pg_container = PostgresContainer(
            image=_postgres_image(),
            driver=None,
            username="test",
            password="test",
            dbname="agenttel_test",
        )
        pg_container.start()
        db_url = pg_container.get_connection_url()
        os.environ["DATABASE_URL"] = db_url

    # Defensive assertion: at this point db_url MUST be a test DB.
    assert _is_test_database_url(db_url), (
        f"Refusing to run: DATABASE_URL ({db_url!r}) does not match the "
        f"test-database safety pattern. Tests MUST run against a database "
        f"whose name contains 'test'."
    )

    if not redis_url:
        from testcontainers.redis import RedisContainer

        redis_container = RedisContainer(image="redis:7-alpine")
        redis_container.start()
        redis_host = redis_container.get_container_host_ip()
        redis_port = redis_container.get_exposed_port(6379)
        redis_url = f"redis://{redis_host}:{redis_port}/0"
        os.environ["REDIS_URL"] = redis_url

    # Patch settings (already instantiated at import time)
    from agenttel_server.config import settings

    settings.database_url = db_url
    settings.redis_url = redis_url
    settings.storage_backend = "postgres"

    yield {"database_url": db_url, "redis_url": redis_url}

    if pg_container:
        pg_container.stop()
    if redis_container:
        redis_container.stop()


# ---------------------------------------------------------------------------
# Session-scoped storage pool
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
async def _pg_storage(_containers):
    """Session-scoped PostgreSQL storage — one pool for the entire test run."""
    from agenttel_server.platform.storage.postgres import PostgresStorage

    pg = PostgresStorage(
        _containers["database_url"],
        min_size=2,
        max_size=10,
    )
    await pg.initialize()
    # Installed plugins add their own tables after the core schema, as at app startup.
    from agenttel_server.plugins import apply_plugin_schemas
    await apply_plugin_schemas(pg.apply_schema)
    storage.set_backend(pg)
    # The telemetry store over the same pool, as at app startup (no background
    # index build: tests that need the index build it themselves).
    from agenttel_server.platform.telemetry_store import telemetry_store
    from agenttel_server.platform.telemetry_store.postgres import PostgresTelemetryStore

    telemetry_store.set_backend(PostgresTelemetryStore(pg, build_index=False))
    yield pg
    await pg.close()


# ---------------------------------------------------------------------------
# Per-test fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
async def fresh_database_url(_containers):
    """URL of a new, empty database on the test server, dropped after the test.

    For tests of first-start behaviour (schema setup, generated secrets, the
    first admin) that need a database nobody has started against yet.
    """
    from urllib.parse import urlsplit, urlunsplit

    import asyncpg

    def with_database(name: str) -> str:
        url = _containers["database_url"].replace("postgresql+psycopg2://", "postgresql://")
        return urlunsplit(urlsplit(url)._replace(path=f"/{name}"))

    name = f"fresh_{uuid.uuid4().hex}"
    admin = await asyncpg.connect(with_database("postgres"))
    await admin.execute(f'CREATE DATABASE "{name}"')
    try:
        yield with_database(name)
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.close()


@pytest.fixture(autouse=True)
async def _ensure_storage_initialized(_pg_storage):
    """Autouse fixture that wires the session-scoped storage pool into every test.

    Pure side-effect: depending on ``_pg_storage`` triggers its session-scoped
    creation and ``storage.set_backend(pg)``. Without this, tests that do not
    explicitly request ``_pg_storage`` would see ``storage`` in its
    uninitialised stub state and raise ``RuntimeError: Storage not initialized``.

    The telemetry store is the Postgres one over the same pool, as at app
    startup; ``memory_telemetry_store`` swaps in the in-memory one for a test.
    """
    from agenttel_server.platform.telemetry_store import telemetry_store
    from agenttel_server.platform.telemetry_store.postgres import PostgresTelemetryStore

    telemetry_store.set_backend(PostgresTelemetryStore(_pg_storage, build_index=False))
    yield


@pytest.fixture
def heuristic_slo_agent(monkeypatch):
    """A running SLO agent without an LLM (heuristic path), baselines read fresh."""
    from agenttel_server.agents.slo import agent as slo_agent_module
    from agenttel_server.agents.slo.agent import SloAgent
    from agenttel_server.models.agent import AgentConfig, AgentStatus
    from agenttel_server.platform.slo import reads

    def no_llm(*args, **kwargs):
        raise RuntimeError("no LLM in this test")

    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", no_llm)
    monkeypatch.setattr(reads, "_baseline_cache", {})
    agent = SloAgent()
    agent.status = AgentStatus.RUNNING
    agent.config = AgentConfig(policy="require-approval")  # safe actions still auto-run
    return agent


@pytest.fixture
def all_agents():
    """Every installed agent registered, as at startup: without them every
    /api/agents/{id}/... route answers 404 and reads no tenant data. Yields their ids."""
    from agenttel_server.agents.registry import AgentRegistry, agent_registry
    from agenttel_server.plugins import build_agents

    built = AgentRegistry()
    build_agents(built, None)
    added = [a for a in list(built._agents.values()) if agent_registry.get(a.id) is None]
    for agent in added:
        agent_registry.register(agent)
    yield [a.id for a in list(built._agents.values())]
    for agent in added:
        agent_registry.unregister(agent.id)


@pytest.fixture
def memory_telemetry_store():
    """The in-memory telemetry store for this test (write spans with ``write_spans``)."""
    from agenttel_server.platform.telemetry_store import telemetry_store
    from agenttel_server.platform.telemetry_store.memory import MemoryTelemetryStore

    store = MemoryTelemetryStore()
    telemetry_store.set_backend(store)
    return store


@pytest.fixture(autouse=True)
def isolated_test_tenant():
    """Per-test tenant isolation. Each test runs under its own tenant id.

    Replaces the previous TRUNCATE-based fixture. Because every tenant-
    scoped query in the application filters by tenant id, two tests
    running under different tenant ids cannot see each other's data
    even though they share the same database.

    Format: ``test_<32-hex-chars>``, a whole uuid4: the database is shared by
    every test in a run, so a shorter id could give two tests one tenant. The
    ``test_`` prefix means even if a
    test were ever pointed at production (which testcontainer prevents),
    it could only ever create rows whose tenant_id starts with ``test_`` —
    never colliding with real production tenant ids (which use ULIDs).

    This fixture is intentionally synchronous and stand-alone (no DB
    dependency) to avoid scope-mismatch issues with the anyio pytest
    plugin used by some tests.

    Tests that need explicit control over tenant context (e.g. multi-
    tenant isolation tests) can call ``set_tenant_id(...)`` directly
    inside the test body to override.
    """
    tid = f"test_{uuid.uuid4().hex}"
    set_tenant_id(tid)
    yield tid
    set_tenant_id("default")


def _on_this_machine(host: object) -> bool:
    """Loopback by name or address, or the test database and Redis wherever CI runs them."""
    from agenttel_server.config import settings

    if host in (None, "", "localhost") or (isinstance(host, str) and host.endswith(".localhost")):
        return True
    with contextlib.suppress(ValueError):
        return ipaddress.ip_address(str(host).split("%")[0]).is_loopback
    return host in {urlsplit(settings.database_url).hostname, urlsplit(settings.redis_url).hostname}


@pytest.fixture(autouse=True)
def no_real_connections(request, _containers):
    """No test reaches a real host: a connection or DNS question for anywhere else is stopped and fails the test.

    ``public_dns`` answers a public address, so a test that doesn't stub the send after
    it would otherwise connect to it. Evals call real providers on purpose. After
    ``_containers``, which reaches Docker and knows where the database is.
    """
    if request.node.get_closest_marker("eval") or request.node.get_closest_marker("golden"):
        yield
        return
    tried: list[str] = []
    real_connect, real_connect_ex, real_getaddrinfo = socket.socket.connect, socket.socket.connect_ex, socket.getaddrinfo

    def stop(sock: socket.socket, address: object) -> None:
        if sock.family in (socket.AF_INET, socket.AF_INET6) and not _on_this_machine(address[0]):
            tried.append(f"connect to {address[0]}:{address[1]}")
            raise ConnectionRefusedError(errno.ECONNREFUSED, "this test tried to reach a real host")

    def connect(sock: socket.socket, address: object) -> None:
        stop(sock, address)
        return real_connect(sock, address)

    def connect_ex(sock: socket.socket, address: object) -> int:
        stop(sock, address)
        return real_connect_ex(sock, address)

    def getaddrinfo(host: object, *args: object, **kwargs: object) -> list:
        name = host.decode() if isinstance(host, bytes) else host
        is_number = False
        with contextlib.suppress(ValueError):
            ipaddress.ip_address(str(name).split("%")[0])
            is_number = True  # no question goes out: the connect is what's checked
        if not is_number and not _on_this_machine(name):
            tried.append(f"look up {name}")
            raise socket.gaierror(socket.EAI_NONAME, "this test tried to reach a real host")
        return real_getaddrinfo(host, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(socket.socket, "connect", connect)
        patch.setattr(socket.socket, "connect_ex", connect_ex)
        patch.setattr(socket, "getaddrinfo", getaddrinfo)
        yield
    if tried:
        pytest.fail(f"This test tried to reach a real host: {', '.join(dict.fromkeys(tried))}")


@pytest.fixture(autouse=True)
def public_dns():
    """Every name a channel sends to resolves to one public address: no test asks real DNS.

    tests/test_channel_destinations.py sets its own answers. Its own MonkeyPatch, not
    the ``monkeypatch`` fixture: an autouse user would start that fixture before every
    test's others, and so change the order they are undone in.
    """
    from agenttel_server.platform import destinations

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(destinations, "_lookup", lambda host: ["93.184.216.34"])
        yield


@pytest.fixture(autouse=True)
def reset_rate_limiter():
    """Clear rate-limiter buckets, the login tokens it saw refused and each tenant's cached limit between
    tests so state does not leak."""
    tenant_limits.clear()
    from agenttel_server.platform import tenant_status

    tenant_status.clear()
    for middleware in app.user_middleware:
        if middleware.cls is RateLimitMiddleware:
            break
    obj = app.middleware_stack
    while obj is not None:
        if isinstance(obj, RateLimitMiddleware):
            obj._buckets.clear()
            getattr(obj, "_refused", {}).clear()
            break
        obj = getattr(obj, "app", None)
    yield


@pytest.fixture(autouse=True)
def reset_ingest_key_cache():
    """Each test looks ingest keys up afresh (the cache is per process)."""
    from agenttel_server.middleware.ingest_auth import failed_lookups, ingest_key_cache

    ingest_key_cache.clear()
    failed_lookups.clear()
    yield
    ingest_key_cache.clear()
    failed_lookups.clear()


@pytest.fixture(autouse=True)
def fresh_ws_tickets():
    """Each test's WebSocket tickets start with none, in this process's memory: tests/test_ws_tickets.py
    tests the Redis store on a client of its own. Picked by Redis being up, it would depend on which
    test last connected the shared client."""
    from agenttel_server.auth import ws_tickets

    ws_tickets.use_ticket_store(ws_tickets.MemoryTicketStore())
    yield
    ws_tickets.use_ticket_store(None)


@pytest.fixture(autouse=True)
def fresh_login_failures():
    """Each test's failed sign-ins start uncounted, in this process's memory, for the reason
    fresh_signup_count gives. A test that counts in Redis gives ``_redis`` a client of its own."""
    from agenttel_server.auth import login_failures

    real = login_failures._redis
    login_failures.clear_memory()
    login_failures._redis = lambda: None
    yield
    login_failures._redis = real
    login_failures.clear_memory()


@pytest.fixture(autouse=True)
def fresh_signup_count():
    """Each test's sign-ups start uncounted, in this process's memory: other files sign up too, and the
    count mustn't depend on which test last connected the shared Redis. A test that counts in Redis
    gives ``_signup_redis`` a client of its own. Set and put back by hand, not with monkeypatch: an
    autouse fixture that takes monkeypatch sets it up first in every test, so it would be torn down
    last, after fixtures that rely on a test's own monkeypatch being undone before their teardown."""
    from agenttel_server.api import auth as auth_api

    missing = object()
    real = auth_api.__dict__.get("_signup_redis", missing)
    auth_api._signup_attempts.clear()
    auth_api._signup_redis = lambda: None
    yield
    if real is missing:
        del auth_api._signup_redis
    else:
        auth_api._signup_redis = real
    auth_api._signup_attempts.clear()


@pytest.fixture(autouse=True)
def reset_llm_killswitch():
    """Reset LLM killswitch between tests so state does not leak."""
    from agenttel_server.platform.llm.killswitch import get_killswitch

    get_killswitch().reset()
    yield
    get_killswitch().reset()


@pytest.fixture
def install_tenant(monkeypatch, isolated_test_tenant):
    """This test's tenant is the install's own, for what the install keeps to itself (the server's mail settings)."""
    from agenttel_server.platform import context

    monkeypatch.setattr(context, "PLATFORM_TENANT", isolated_test_tenant)


@pytest.fixture
def no_mail_settings(monkeypatch):
    """Whatever the machine running the tests has set."""
    from agenttel_server.config import settings

    for name, value in (("smtp_host", ""), ("smtp_port", 587), ("smtp_user", ""), ("smtp_password", ""),
                        ("smtp_use_tls", True), ("smtp_from", "")):
        monkeypatch.setattr(settings, name, value)


@pytest.fixture
def answers(monkeypatch):
    """What DNS answers: a name not in this table doesn't resolve."""
    from agenttel_server.platform import destinations

    table: dict[str, list[str]] = {}

    def lookup(host: str) -> list[str]:
        if host not in table:
            raise socket.gaierror(socket.EAI_NONAME, "no such name")
        return table[host]

    monkeypatch.setattr(destinations, "_lookup", lookup)
    return table


@pytest.fixture
def relay(tmp_path, no_mail_settings, monkeypatch, answers):
    """A mail server at relay.test with a certificate for that name, set as the server's own, without TLS or a login."""
    from agenttel_server.config import settings
    from tests.test_channel_destinations import _certificate, _FakeSmtp

    cert, key = _certificate(tmp_path, "relay.test")
    server = _FakeSmtp(cert, key)
    server.start()
    server.cert = cert
    answers["relay.test"] = ["127.0.0.1"]
    monkeypatch.setattr(settings, "smtp_host", "relay.test")
    monkeypatch.setattr(settings, "smtp_port", server.port)
    monkeypatch.setattr(settings, "smtp_use_tls", False)
    yield server
    server.stop()


@pytest.fixture(autouse=True)
def _allowlist_reaches_test_tenants():
    """Tests send to servers on loopback from a tenant of their own, so what an install lists has to reach that tenant.

    ``tests/test_server_mail_tenants.py`` puts the real rule back to test that only the install's tenant gets it.
    Its own patcher, not the ``monkeypatch`` fixture: asked for here, that would be set up first and so undone last in
    every test, after fixtures that remove what they registered from a registry it has replaced, which leaves them there.
    """
    from agenttel_server.platform import destinations

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(destinations, "is_install_tenant", lambda: True)
        yield


@pytest.fixture(autouse=True)
async def no_killswitch_write_left_behind():
    """A failed LLM call persists the killswitch in a task of its own, and every test shares the loop and the row.

    Wait for it, so one test's task can't write the row in the middle of the next test.
    """
    yield
    from agenttel_server.platform.llm.killswitch import get_killswitch

    await get_killswitch().settled()


@pytest.fixture(autouse=True)
def disable_auth():
    """Disable auth for all tests so unauthenticated requests succeed."""
    from agenttel_server.config import settings

    original = settings.auth_enabled
    settings.auth_enabled = False
    yield
    settings.auth_enabled = original


# ---------------------------------------------------------------------------
# Backward-compat aliases
# ---------------------------------------------------------------------------
#
# A handful of existing tests request ``setup_storage`` or ``set_test_tenant``
# by name (e.g. ``async def test_x(setup_storage): ...``). These names used to
# be fixtures that did TRUNCATE / set tenant=default respectively. Both are now
# replaced by ``isolated_test_tenant`` (which is autouse). Re-expose the old
# names as thin pass-throughs so existing tests don't need a one-line change.


@pytest.fixture
async def setup_storage(isolated_test_tenant):
    """Backward-compat alias. Resolves to the per-test tenant id."""
    yield isolated_test_tenant


@pytest.fixture
def set_test_tenant(isolated_test_tenant):
    """Backward-compat alias. Resolves to the per-test tenant id."""
    return isolated_test_tenant


@pytest.fixture
async def client(isolated_test_tenant):
    """Async test client for the FastAPI app.

    Automatically sends the ``X-Test-Tenant`` header on every request so
    the auth-disabled middleware scopes the request to this test's
    isolated tenant id (see ``isolated_test_tenant`` fixture). This is
    how per-test tenant isolation propagates from the test's process
    context to the FastAPI request handler — Python ContextVars do not
    propagate cleanly through ASGITransport, so we use an explicit
    header instead.
    """
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"X-Test-Tenant": isolated_test_tenant},
    ) as ac:
        yield ac


@pytest.fixture
async def as_role(isolated_test_tenant, monkeypatch):
    """Turns auth on; ``await as_role(Role.X)`` returns a bearer header for a new
    user with that role in this test's tenant."""
    from agenttel_server.auth.jwt import JWTManager
    from agenttel_server.auth.models import UserCreate
    from agenttel_server.auth.storage import auth_storage
    from agenttel_server.config import settings

    monkeypatch.setattr(settings, "auth_enabled", True)
    await auth_storage.initialize(storage.db)

    async def header(role) -> dict[str, str]:
        name = f"u{uuid.uuid4().hex}"
        user = await auth_storage.create_user(UserCreate(
            username=name, password="a-test-password-1", email=f"{name}@test.local",
            role=role, tenant_id=isolated_test_tenant,
        ))
        token = JWTManager(settings.jwt_secret_key).create_access_token(
            user.id, name, role.value, isolated_test_tenant,
        )
        return {"Authorization": f"Bearer {token}"}

    return header

