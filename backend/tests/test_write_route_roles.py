"""Who can change what: a viewer changes nothing anyone else relies on.

    every non-GET route the app serves, as a viewer, no body
    (walked from the routers: a hidden route isn't in the OpenAPI spec, and a mount's aren't either)
        401 or 403 forbidden_role ──▶ fine
        in VIEWER_MAY ──────────────▶ fine, and the entry says why
        anything else ──────────────▶ this test fails

So a new write route can't ship open by accident: give it ``require_operator`` or
``require_role(Role.ADMIN)``, or add it to VIEWER_MAY and say why. A role checked as a
dependency answers before the body is read; a role checked later in the handler
answers 422 here, and fails, because the sweep can't tell that from an open route. A mounted
app's routes are swept too, and a Mount nobody listed in KNOWN_MOUNTS fails.
"""

from __future__ import annotations

import uuid
from unittest.mock import MagicMock

import fastapi.routing
import pytest
from fastapi import APIRouter, FastAPI
from httpx import ASGITransport, AsyncClient
from starlette.routing import BaseRoute, Mount, Route

from agenttel_server.agents.base import BaseAgent
from agenttel_server.agents.registry import agent_registry
from agenttel_server.api.chat import MAX_HISTORY_MESSAGE_CHARS, MAX_HISTORY_MESSAGES
from agenttel_server.auth.dependencies import caller_is_a_key
from agenttel_server.auth.errors import register_auth_error_handlers
from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import Role, UserCreate
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.main import app, include_mcp_routes
from agenttel_server.middleware.rate_limit import RateLimitMiddleware
from agenttel_server.models.agent import AgentAction
from agenttel_server.platform.context import set_tenant_id
from agenttel_server.plugins import viewer_writes

# What a viewer may call. Keep it small: each entry changes nothing shared.
VIEWER_MAY: dict[str, str] = {
    "POST /api/auth/login": "how anyone gets a token",
    "POST /api/auth/signup": "public, off by default, and makes the caller's own new tenant",
    "POST /api/auth/password": "the caller's own password; the current one is required",
    "POST /api/auth/ws-ticket": "a one-time ticket for the caller's own live socket, which sees what they can read",
    "POST /api/auth/api-keys": "the caller's own key, which can't outrank them; a person only, a key can't make one",
    "DELETE /api/auth/api-keys/{key_id}": "only the caller's own keys, and never with a key ranking below the target",
    "POST /api/notifications/{notification_id}/read": "the caller's own inbox",
    "POST /api/notifications/mark-all-read": "the caller's own inbox",
    "POST /api/chat": "a question: it reads the tenant's data and stores nothing, but each one spends LLM tokens, so its length is capped",
    "POST /api/error-budget/what-if": "a sum over the tenant's budgets; stores nothing",
    "POST /api/slos/preview": "measures a definition over the tenant's telemetry; stores nothing",
    "POST /api/agents/error-budget-agent/what-if": "the same sum under the agent's path",
    "POST /api/metrics/rollup": "answers 410 to everyone: it tells old clients it's gone",
}

# Only mounted with MCP_ENABLED (test_every_mcp_write_refuses_a_viewer).
VIEWER_MAY_MCP: dict[str, str] = {
    "POST /mcp": "tools/list and read tools; a write tool needs an operator (test_mcp_auth.py)",
}

# Each mount in the app, and why it is there. A mount's routes are swept like any other.
KNOWN_MOUNTS: dict[str, str] = {}

WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _url(path: str) -> str:
    # An id nothing has: a route that gets past the role layer still answers its 404.
    while "{" in path:
        path = path[:path.index("{")] + "x" + path[path.index("}") + 1:]
    return path


def _flat_routes(routes: list[BaseRoute]) -> list[BaseRoute]:
    """``routes`` with every included router opened up, each route with its full path.

    A recent FastAPI keeps an included router as one entry and resolves it when asked.
    """
    iter_contexts = getattr(fastapi.routing, "iter_route_contexts", None)
    return list(routes) if iter_contexts is None else list(iter_contexts(routes))


def _mounts(routes: list[BaseRoute], prefix: str = "") -> list[str]:
    found: list[str] = []
    for route in _flat_routes(routes):
        inner = getattr(route, "original_route", route)
        if isinstance(inner, Mount):
            found.append(prefix + inner.path)
            found.extend(_mounts(inner.routes, prefix + inner.path))
    return found


def _writes(target: FastAPI) -> list[tuple[str, str]]:
    return _route_writes(target.routes)


def _route_writes(routes: list[BaseRoute], prefix: str = "") -> list[tuple[str, str]]:
    """Every (method, path) that writes, wherever it sits: hidden, included or under a mount."""
    found: list[tuple[str, str]] = []
    for route in _flat_routes(routes):
        inner = getattr(route, "original_route", route)
        if isinstance(inner, Mount):
            found.extend(_route_writes(inner.routes, prefix + inner.path))
        elif isinstance(inner, Route):  # fastapi's APIRoute is one too; a websocket isn't, and only sends here
            methods = route.methods or set()
            found.extend((method, prefix + route.path) for method in sorted(methods & WRITE_METHODS))
    return sorted(set(found))


def _clear_rate_limits() -> None:
    obj = app.middleware_stack
    while obj is not None:
        if isinstance(obj, RateLimitMiddleware):
            obj._buckets.clear()
        obj = getattr(obj, "app", None)


@pytest.fixture
async def auth_on(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    await auth_storage.initialize(storage.db)


async def _bearer(role: Role, tenant: str | None = None) -> dict[str, str]:
    """A new user with this role, by default alone in a new tenant."""
    tenant = tenant or f"t-{uuid.uuid4().hex[:8]}"
    name = f"u{uuid.uuid4().hex[:10]}"
    user = await auth_storage.create_user(UserCreate(
        username=name, password="a-test-password-1", email=f"{name}@test.local", role=role, tenant_id=tenant,
    ))
    token = JWTManager(settings.jwt_secret_key).create_access_token(user.id, name, role.value, tenant)
    return {"Authorization": f"Bearer {token}"}


async def _open_to_a_viewer(client: AsyncClient, routes: list[tuple[str, str]], viewer: dict) -> list[str]:
    """Each route a viewer gets past the role layer on, with what it answered."""
    open_routes = []
    for method, path in routes:
        _clear_rate_limits()
        try:
            resp = await client.request(method, _url(path), headers=viewer)
        except Exception as exc:  # noqa: BLE001 - past the role layer and it failed: still open
            open_routes.append(f"{method} {path}: {type(exc).__name__}")
            continue
        refused = resp.status_code == 401 or (
            resp.status_code == 403 and resp.json().get("error", {}).get("code") == "forbidden_role"
        )
        if not refused:
            open_routes.append(f"{method} {path}: {resp.status_code}")
    return open_routes


async def test_no_write_route_is_open_to_a_viewer_by_accident(client, auth_on):
    routes = _writes(app)
    assert len(routes) > 60  # the sweep really covered the API; the core alone has about 75

    allowed = VIEWER_MAY | viewer_writes()  # the plugins name their own (PluginContext.add_viewer_writes)
    checked = [(m, p) for m, p in routes if f"{m} {p}" not in allowed]
    open_routes = await _open_to_a_viewer(client, checked, await _bearer(Role.VIEWER))

    assert open_routes == [], "a viewer gets past the role layer here; give it a role, or add it to VIEWER_MAY (a plugin: add_viewer_writes):\n" + "\n".join(open_routes)


def test_the_sweep_sees_a_hidden_route_a_router_inside_a_router_and_a_mount():
    target = FastAPI()
    inner = APIRouter()

    @inner.post("/nested", include_in_schema=False)
    async def nested() -> None: ...

    outer = APIRouter()
    outer.include_router(inner, prefix="/inner")

    @outer.delete("/open-hidden", include_in_schema=False)
    async def open_hidden() -> None: ...

    @outer.get("/just-reading", include_in_schema=False)
    async def just_reading() -> None: ...

    target.include_router(outer, prefix="/api")

    mounted = FastAPI()

    @mounted.post("/under-a-mount")
    async def under_a_mount() -> None: ...

    deeper = FastAPI()

    @deeper.put("/deeper")
    async def under_two() -> None: ...

    mounted.mount("/two", deeper)
    target.mount("/api/sub", mounted)

    assert _writes(target) == [
        ("DELETE", "/api/open-hidden"),
        ("POST", "/api/inner/nested"),
        ("POST", "/api/sub/under-a-mount"),
        ("PUT", "/api/sub/two/deeper"),
    ]
    assert _mounts(target.routes) == ["/api/sub", "/api/sub/two"]


def test_no_mount_is_there_that_nobody_listed():
    """A mount brings its own routes and its own middleware: someone has to have looked at it."""
    assert sorted(set(_mounts(app.routes)) - set(KNOWN_MOUNTS)) == [], "say why in KNOWN_MOUNTS"
    assert sorted(set(KNOWN_MOUNTS) - set(_mounts(app.routes))) == []


def _mcp_app() -> FastAPI:
    target = FastAPI()
    register_auth_error_handlers(target)
    include_mcp_routes(target)
    return target


def test_every_entry_in_the_allowlists_is_a_served_route_and_says_why():
    """An entry whose route is gone would quietly allow whatever takes its path next."""
    served = {f"{m} {p}" for m, p in _writes(app)}
    assert sorted(set(VIEWER_MAY) - served) == []
    assert all(reason.strip() for reason in VIEWER_MAY.values())

    served_mcp = {f"{m} {p}" for m, p in _writes(_mcp_app())}
    assert sorted(set(VIEWER_MAY_MCP) - served_mcp) == []
    assert all(reason.strip() for reason in VIEWER_MAY_MCP.values())


async def test_every_mcp_write_refuses_a_viewer(auth_on):
    """The MCP routes are mounted only with MCP_ENABLED, so the app above hasn't got them."""
    mcp_app = _mcp_app()
    routes = _writes(mcp_app)
    assert ("POST", "/mcp") in routes

    async with AsyncClient(transport=ASGITransport(app=mcp_app), base_url="http://test") as client:
        checked = [(m, p) for m, p in routes if f"{m} {p}" not in VIEWER_MAY_MCP]
        assert await _open_to_a_viewer(client, checked, await _bearer(Role.VIEWER)) == []


# --- channels, the LLM test and the digest ------------------------------------------------

CHANNEL_AND_SEND_ROUTES = [
    ("POST", "/api/notifications/channels"),
    ("PATCH", "/api/notifications/channels/x"),
    ("DELETE", "/api/notifications/channels/x"),
    ("POST", "/api/notifications/channels/x/test"),
    ("POST", "/api/settings/llm/test"),
    ("POST", "/api/digest/send"),
]


@pytest.mark.parametrize(("method", "path"), CHANNEL_AND_SEND_ROUTES)
async def test_a_viewer_cant_touch_channels_or_send_anything(client, auth_on, method, path):
    resp = await client.request(method, path, json={}, headers=await _bearer(Role.VIEWER))
    assert resp.status_code == 403, resp.text
    assert resp.json()["error"]["code"] == "forbidden_role"


async def test_another_tenants_viewer_cant_read_a_channels_config(client, auth_on):
    path = "/api/notifications/channels"
    tenant, other = f"t-{uuid.uuid4().hex[:8]}", f"t-{uuid.uuid4().hex[:8]}"
    created = await client.post(path, json={
        "name": "their-hook", "channel_type": "webhook", "config": {"url": "https://hooks.example.com/their-secret-path"},
    }, headers=await _bearer(Role.ADMIN, tenant))
    assert created.status_code in (200, 201), created.text
    channel_id = created.json()["data"]["id"]

    viewer = await _bearer(Role.VIEWER, other)
    listed = await client.get(path, headers=viewer)
    assert listed.status_code == 200, listed.text
    assert "their-hook" not in listed.text
    assert "example.com" not in listed.text
    one = await client.get(f"{path}/{channel_id}", headers=viewer)
    assert one.status_code == 404, one.text
    assert "example.com" not in one.text

    # Their own viewer can, masked: the route isn't simply empty for everyone.
    own = await client.get(f"{path}/{channel_id}", headers=await _bearer(Role.VIEWER, tenant))
    assert own.status_code == 200, own.text
    assert "their-secret-path" not in own.text


# --- the role each restricted core route needs ---------------------------------------------

ADMIN_ROUTES = [
    ("POST", "/api/data-sources/keys"),
    ("DELETE", "/api/data-sources/keys/x"),
    ("POST", "/api/data-sources/keys/x/rotate"),
    ("POST", "/api/data-sources/x/rotate"),
    ("POST", "/api/llm-usage/budget"),
    ("POST", "/api/llm/usage/budget"),
    ("POST", "/api/settings/business-value"),
    ("PATCH", "/api/settings/preferences"),
    ("PATCH", "/api/agents/slo-agent/config"),
]

OPERATOR_ROUTES = [
    ("POST", "/api/agents/slo-agent/generate-report"),
    ("POST", "/api/agents/slo-agent/start"),
    ("POST", "/api/agents/slo-agent/stop"),
    ("POST", "/api/slos"),
    ("POST", "/api/slos/composite"),
    ("PATCH", "/api/slos/x"),
    ("POST", "/api/slos/proposals/accept-all"),
    ("PATCH", "/api/slos/proposals/x"),
    ("POST", "/api/slos/proposals/x/accept"),
    ("POST", "/api/slos/proposals/x/reject"),
    ("POST", "/api/slos/proposals/x/snooze"),
    ("POST", "/api/slos/proposals/x/dismiss"),
]


@pytest.mark.parametrize(("method", "path"), ADMIN_ROUTES)
async def test_config_needs_an_admin(client, auth_on, method, path):
    tenant = f"t-{uuid.uuid4().hex[:8]}"
    for role, message in ((Role.VIEWER, "Requires role: admin"), (Role.OPERATOR, "Requires role: admin")):
        resp = await client.request(method, path, headers=await _bearer(role, tenant))
        assert resp.status_code == 403, f"{role}: {resp.text}"
        assert resp.json()["error"] == {"code": "forbidden_role", "message": message}
    # A tenant's own admin passes the role layer: whatever it answers next isn't a role's 403.
    resp = await client.request(method, path, headers=await _bearer(Role.ADMIN, tenant))
    assert resp.status_code != 403, resp.text


@pytest.mark.parametrize(("method", "path"), OPERATOR_ROUTES)
async def test_daily_work_needs_an_operator(client, auth_on, method, path):
    tenant = f"t-{uuid.uuid4().hex[:8]}"
    resp = await client.request(method, path, headers=await _bearer(Role.VIEWER, tenant))
    assert resp.status_code == 403, resp.text
    assert resp.json()["error"] == {"code": "forbidden_role", "message": "Requires role: operator, admin"}
    resp = await client.request(method, path, headers=await _bearer(Role.OPERATOR, tenant))
    assert resp.status_code != 403, resp.text


# --- key management: a key can't revoke a key that outranks it -----------------------------


async def _key(client: AsyncClient, owner: dict[str, str], role: str) -> tuple[str, dict[str, str]]:
    resp = await client.post("/api/auth/api-keys", json={"name": f"{role} key", "role": role}, headers=owner)
    assert resp.status_code == 201, resp.text
    return resp.json()["details"]["id"], {"X-API-Key": resp.json()["key"]}


async def test_a_key_cant_revoke_a_key_that_outranks_it(client, auth_on):
    admin = await _bearer(Role.ADMIN)
    admin_key_id, admin_key = await _key(client, admin, "admin")
    operator_key_id, operator_key = await _key(client, admin, "operator")
    viewer_key_id, viewer_key = await _key(client, admin, "viewer")

    for caller, target in ((viewer_key, admin_key_id), (viewer_key, operator_key_id), (operator_key, admin_key_id)):
        resp = await client.delete(f"/api/auth/api-keys/{target}", headers=caller)
        assert resp.status_code == 403, resp.text
        assert resp.json()["error"]["code"] == "forbidden_role"

    assert {k["id"] for k in (await client.get("/api/auth/api-keys", headers=admin)).json()} == {
        admin_key_id, operator_key_id, viewer_key_id,
    }

    # Its own rank and below are fine.
    assert (await client.delete(f"/api/auth/api-keys/{viewer_key_id}", headers=viewer_key)).status_code == 204
    assert (await client.delete(f"/api/auth/api-keys/{operator_key_id}", headers=admin_key)).status_code == 204


async def test_a_person_signed_in_can_revoke_any_of_their_own_keys(client, auth_on):
    """Someone demoted can still revoke the key they made before: only a key is held to its rank."""
    tenant = f"t-{uuid.uuid4().hex[:8]}"
    name = f"u{uuid.uuid4().hex[:10]}"
    user = await auth_storage.create_user(UserCreate(
        username=name, password="a-test-password-1", email=f"{name}@test.local", role=Role.ADMIN, tenant_id=tenant,
    ))
    token = JWTManager(settings.jwt_secret_key).create_access_token(user.id, name, Role.ADMIN.value, tenant)
    signed_in = {"Authorization": f"Bearer {token}"}
    key_id, _ = await _key(client, signed_in, "admin")

    await auth_storage.update_user_role(user.id, Role.VIEWER)

    assert (await client.delete(f"/api/auth/api-keys/{key_id}", headers=signed_in)).status_code == 204


@pytest.mark.parametrize("role", ["viewer", "operator", "admin"])
async def test_only_a_person_signed_in_makes_a_key(client, auth_on, role):
    """A leaked key mustn't be able to make another that outlives it."""
    admin = await _bearer(Role.ADMIN)
    key_id, key = await _key(client, admin, role)

    made = await client.post("/api/auth/api-keys", json={"name": "child", "role": "viewer"}, headers=key)
    assert made.status_code == 403, made.text
    assert made.json()["error"]["code"] == "forbidden_role"
    assert {k["id"] for k in (await client.get("/api/auth/api-keys", headers=admin)).json()} == {key_id}

    # With a Basic header, an empty bearer or none, the caller is still the key.
    for extra in ({"Authorization": "Basic Zm9vOmJhcg=="}, {"Authorization": "Bearer "}):
        made = await client.post("/api/auth/api-keys", json={"name": "child", "role": "viewer"}, headers={**key, **extra})
        assert made.status_code in (401, 403), made.text
    assert {k["id"] for k in (await client.get("/api/auth/api-keys", headers=admin)).json()} == {key_id}


async def test_what_a_key_can_still_do_on_the_key_routes(client, auth_on):
    admin = await _bearer(Role.ADMIN)
    viewer_key_id, viewer_key = await _key(client, admin, "viewer")
    admin_key_id, _ = await _key(client, admin, "admin")

    listed = await client.get("/api/auth/api-keys", headers=viewer_key)
    assert {k["id"] for k in listed.json()} == {viewer_key_id, admin_key_id}
    assert viewer_key["X-API-Key"] not in listed.text  # names and roles, never a key itself

    assert (await client.delete(f"/api/auth/api-keys/{viewer_key_id}", headers=viewer_key)).status_code == 204
    assert (await client.get("/api/auth/me", headers=viewer_key)).status_code == 401


async def test_a_key_that_made_another_before_this_rule_leaves_it_working(client, auth_on):
    """Keys have no parent to revoke with: a child made earlier stays until it is revoked itself."""
    admin = await _bearer(Role.ADMIN)
    parent_id, parent = await _key(client, admin, "viewer")
    _, child = await _key(client, admin, "viewer")  # as a key could make one, before

    assert (await client.delete(f"/api/auth/api-keys/{parent_id}", headers=admin)).status_code == 204

    assert (await client.get("/api/auth/me", headers=parent)).status_code == 401
    assert (await client.get("/api/auth/me", headers=child)).status_code == 200


# --- an agent's settings: start and stop are an operator's, the rest an admin's ---------------


class _SettingsAgent(BaseAgent):
    def __init__(self) -> None:
        super().__init__(agent_id="roles-settings-agent", name="Stub", description="Test agent", runtime=MagicMock())
        self.memory = None

    async def observe(self) -> dict[str, object]:
        return {}

    async def reason(self, observations: dict[str, object]) -> dict[str, object]:
        return {}

    async def decide(self, analysis: dict[str, object]) -> list[AgentAction]:
        return []

    async def act(self, action: AgentAction) -> AgentAction:
        return action


@pytest.fixture
def settings_agent():
    agent = _SettingsAgent()
    agent_registry._agents[agent.id] = agent
    yield agent
    agent_registry._agents.pop(agent.id, None)


@pytest.mark.parametrize("change", [
    {"policy": "auto-approve"},
    {"policy": "disabled"},
    {"params": {"threshold": 3}},
    {"policy": "auto-approve", "enabled": True},
])
async def test_an_operator_cant_change_an_agents_policy_or_params(client, auth_on, settings_agent, change):
    tenant = f"t-{uuid.uuid4().hex[:8]}"
    resp = await client.patch(
        f"/api/agents/{settings_agent.id}/config", json=change, headers=await _bearer(Role.OPERATOR, tenant),
    )
    assert resp.status_code == 403, resp.text
    assert resp.json()["error"] == {"code": "forbidden_role", "message": "Requires role: admin"}
    set_tenant_id(tenant)
    assert await storage.list_agent_settings(tenant) == {}
    assert settings_agent.config.policy == settings_agent.default_config.policy

    resp = await client.patch(
        f"/api/agents/{settings_agent.id}/config", json=change, headers=await _bearer(Role.ADMIN, tenant),
    )
    assert resp.status_code == 200, resp.text


async def test_an_operator_can_still_start_and_stop_an_agent(client, auth_on, settings_agent):
    tenant = f"t-{uuid.uuid4().hex[:8]}"
    operator = await _bearer(Role.OPERATOR, tenant)

    assert (await client.post(f"/api/agents/{settings_agent.id}/stop", headers=operator)).status_code == 200
    assert (await storage.list_agent_settings(tenant))[settings_agent.id].enabled is False
    assert (await client.post(f"/api/agents/{settings_agent.id}/start", headers=operator)).status_code == 200
    assert (await storage.list_agent_settings(tenant))[settings_agent.id].enabled is True


# --- /api/chat: a question's length is capped ------------------------------------------------


async def test_a_chat_message_has_a_length_limit(client, auth_on, monkeypatch):
    calls = []

    class Provider:
        async def complete(self, **kwargs):
            calls.append(kwargs)

            class Reply:
                content = "ok"

            return Reply()

    import agenttel_server.api.chat as chat

    monkeypatch.setattr(chat, "get_provider", lambda: Provider())
    viewer = await _bearer(Role.VIEWER)

    resp = await client.post("/api/chat", json={"message": "x" * (chat.MAX_MESSAGE_CHARS + 1)}, headers=viewer)
    assert resp.status_code == 422, resp.text
    assert calls == []

    resp = await client.post("/api/chat", json={"message": "x" * chat.MAX_MESSAGE_CHARS}, headers=viewer)
    assert resp.status_code == 200, resp.text
    assert len(calls) == 1


@pytest.mark.parametrize("history", [
    [{"role": "user", "content": "x"}] * (MAX_HISTORY_MESSAGES + 1),
    [{"role": "user", "content": "x" * (MAX_HISTORY_MESSAGE_CHARS + 1)}],
    [{"role": "x" * 100_000, "content": "x"}],
])
async def test_a_chats_history_has_a_limit(client, auth_on, monkeypatch, history):
    calls = []

    class Provider:
        async def complete(self, **kwargs):
            calls.append(kwargs)

            class Reply:
                content = "ok"

            return Reply()

    import agenttel_server.api.chat as chat

    monkeypatch.setattr(chat, "get_provider", lambda: Provider())

    resp = await client.post("/api/chat", json={"message": "hi", "history": history}, headers=await _bearer(Role.VIEWER))

    assert resp.status_code == 422, resp.text
    assert calls == []


async def test_the_history_a_screen_sends_passes(client, auth_on, monkeypatch):
    import agenttel_server.api.chat as chat

    class Provider:
        async def complete(self, **kwargs):
            class Reply:
                content = "ok"

            return Reply()

    monkeypatch.setattr(chat, "get_provider", lambda: Provider())
    history = [
        {"role": "user" if i % 2 else "assistant", "content": "x" * MAX_HISTORY_MESSAGE_CHARS}
        for i in range(MAX_HISTORY_MESSAGES)
    ]

    resp = await client.post("/api/chat", json={"message": "hi", "history": history}, headers=await _bearer(Role.VIEWER))

    assert resp.status_code == 200, resp.text


# --- a key can't make a person either -----------------------------------------------------------


@pytest.mark.parametrize(("path", "extra"), [
    ("/api/team/users", {}),
    ("/api/auth/register", {"password": "a-test-password-1"}),
])
async def test_a_key_cant_add_a_person(client, auth_on, path, extra):
    """A person it added could sign in and make a key that outlives the one that made them."""
    tenant = f"t-{uuid.uuid4().hex[:8]}"
    admin = await _bearer(Role.ADMIN, tenant)
    _, key = await _key(client, admin, "admin")
    name = f"u{uuid.uuid4().hex[:8]}"
    body = {"username": name, "email": f"{name}@test.local", "role": "admin", **extra}

    resp = await client.post(path, json=body, headers=key)

    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "forbidden_role"
    assert await auth_storage.get_user_by_username(name) is None

    assert (await client.post(path, json=body, headers={**key, "Authorization": "bearer  "})).status_code == 403
    assert (await client.post(path, json=body, headers={**key, "Authorization": "Bearer garbage"})).status_code == 401


@pytest.mark.parametrize(("path", "extra"), [
    ("/api/team/users", {}),
    ("/api/auth/register", {"password": "a-test-password-1"}),
])
async def test_with_auth_off_an_ignored_key_header_stops_nothing(client, monkeypatch, path, extra):
    """With auth off the header authenticates nobody, so the caller isn't a key."""
    monkeypatch.setattr(settings, "auth_enabled", False)
    await auth_storage.initialize(storage.db)
    name = f"u{uuid.uuid4().hex[:8]}"
    body = {"username": name, "email": f"{name}@test.local", "role": "viewer", **extra}

    resp = await client.post(path, json=body, headers={"X-API-Key": "anything"})

    assert resp.status_code == 201, resp.text


def test_only_with_auth_on_is_a_key_header_a_key(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", False)
    assert caller_is_a_key(None, "anything") is False

    monkeypatch.setattr(settings, "auth_enabled", True)
    assert caller_is_a_key(None, "anything") is True
    assert caller_is_a_key(None, None) is False


@pytest.mark.parametrize(("path", "extra"), [
    ("/api/team/users", {}),
    ("/api/auth/register", {"password": "a-test-password-1"}),
])
async def test_a_person_signed_in_still_adds_a_person(client, auth_on, path, extra):
    admin = await _bearer(Role.ADMIN, f"t-{uuid.uuid4().hex[:8]}")
    name = f"u{uuid.uuid4().hex[:8]}"

    resp = await client.post(path, json={"username": name, "email": f"{name}@test.local", "role": "viewer", **extra}, headers=admin)

    assert resp.status_code == 201, resp.text
