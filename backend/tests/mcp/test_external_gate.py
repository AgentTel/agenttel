"""A call to an external MCP server's tool goes through the action gate (mcp/external_agent.py, platform/actions.py).

    only a person over POST /mcp ──▶ an agent's or a chat's call, or pool, never has an external tool
    a tool marked readOnlyHint: true, its server's hints trusted by an admin
                                     ──▶ the call at once, as auto-approve, one row executed (untrusted: its policy)
    any other: the server's policy, require-approval until an admin sets another for its URL
                               ├─ auto-approve ──▶ the call, its answer to the caller, one row executed
                               ├─ require-approval ──▶ no call; a request that runs it once approved, if the
                               │                       server is still at that URL and has the tool; the answer
                               │                       kept, redacted and capped, on that run's row, for the
                               │                       person who asked, operators and admins
                               ├─ record-only ──▶ no call; one row skipped
                               └─ deny, rate-limited ──▶ no call; one row denied; "Denied by policy"
    the arguments kept on a row or a request ──▶ redacted and capped; a request holds them sealed to run with,
                                                 on no row, gone from it once decided; too large to hold:
                                                 one failed row
    the gate's time ──▶ outside the tool's limit: a call that ran out of its time still gets its row

Before, a call skipped the policy and wrote no row; then every call, reads too, followed AGENT_DEFAULT_POLICY.
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from agenttel_server.agents.capabilities import capability_registry
from agenttel_server.auth.errors import register_auth_error_handlers
from agenttel_server.auth.models import Role
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.main import include_mcp_routes
from agenttel_server.mcp import external_agent
from agenttel_server.mcp.external_agent import (
    ARGUMENTS_TOO_LARGE,
    CALL_EXTERNAL_TOOL,
    COULDNT_REACH,
    MAX_HELD_ARGUMENT_BYTES,
    MAX_STORED_ARGUMENT_BYTES,
    NOT_FOR_AGENTS,
    SERVER_MOVED,
    TOOL_GONE,
    ServerPolicy,
    _gated_call,
    external_agent_connector,
    save_server_policy,
    server_policy,
    server_settings,
)
from agenttel_server.mcp.models import ExternalMcpServer, McpToolSchema
from agenttel_server.models.agent import RECORDED_ONLY_STATUS
from agenttel_server.models.approval import SEALED_PARAM, ApprovalDecision
from agenttel_server.models.capabilities import ToolCallContext, ToolErrorCode, ToolFailedError
from agenttel_server.platform.actions import REFUSED_BY_POLICY
from agenttel_server.platform.approval import approval_workflow
from agenttel_server.platform.audit import audit_logger
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.policy import TenantActionCaps, policy_engine
from agenttel_server.platform.redaction import REDACTED
from tests.mcp.test_external_address_shown import _bearer
from tests.mcp.test_external_agent import (
    SAMPLE_TOOLS_V1,
    _make_mock_post,
    _stream_from,
    _tools_call_response,
    _tools_list_response,
)

pytestmark = pytest.mark.asyncio

NAME = "deploys"
AGENT_ID = f"external:{NAME}"
URL = "http://external-mcp.example.com/mcp"
READ_ONLY_TOOL = {
    "name": "list_envs",
    "description": "List the environments it deploys to",
    "inputSchema": {"type": "object", "properties": {"token": {"type": "string"}}},
    "annotations": {"readOnlyHint": True},
}
SECRET_TOOL = {
    "name": "deploy",
    "description": "Deploy a release to an environment",
    "inputSchema": {
        "type": "object",
        "properties": {"env": {"type": "string"}, "api_token": {"type": "string"}, "notes": {"type": "string"}},
        "required": ["env"],
    },
}
TOOLS = [*SAMPLE_TOOLS_V1, READ_ONLY_TOOL, SECRET_TOOL]
ANSWER = {"status": "deployed", "session_token": "SERVER-SECRET"}


@contextmanager
def _server_answers(post: AsyncMock):
    with patch("agenttel_server.mcp.external_agent.httpx.AsyncClient") as client:
        instance = AsyncMock()
        instance.post = post
        instance.stream = _stream_from(instance.post)
        instance.__aenter__ = AsyncMock(return_value=instance)
        instance.__aexit__ = AsyncMock(return_value=False)
        client.return_value = instance
        yield


def _tool_calls(post: AsyncMock) -> list[dict]:
    """The arguments of each tools/call the server got."""
    return [
        call.kwargs["json"]["params"]["arguments"] for call in post.call_args_list
        if call.kwargs.get("json", {}).get("method") == "tools/call"
    ]


def _server(url: str = URL) -> ExternalMcpServer:
    return ExternalMcpServer(name=NAME, url=url, tenant_id=get_tenant_id())


@pytest.fixture
async def connected():
    """A server of this tenant's, connected, with its tools; the mock that answers for it."""
    post = _make_mock_post(_tools_list_response(TOOLS), _tools_call_response(ANSWER))
    with _server_answers(post):
        await external_agent_connector.connect(_server())
        try:
            yield post
        finally:
            await external_agent_connector.disconnect(NAME, get_tenant_id())


async def _set_policy(policy: str, *, trust: bool = False) -> None:
    await save_server_policy(
        external_agent_connector.get_server(NAME, get_tenant_id()), policy, updated_by="admin", trust_read_only_hints=trust,
    )


async def _call(post: AsyncMock, tool: str = "get_deploy_status", args: dict | None = None):
    context = ToolCallContext(tenant_id=get_tenant_id(), caller_agent_id="mcp", person="dana")
    with _server_answers(post):
        return await capability_registry.call_tool(AGENT_ID, tool, args or {"env": "prod"}, context)


async def _rows() -> list[tuple[str, str, str | None]]:
    return [(e.action_type, e.status, e.actor) for e in await audit_logger.list_entries(agent_id=AGENT_ID)]


async def _approve(post: AsyncMock):
    [request] = await approval_workflow.list_all()
    with _server_answers(post):
        return await approval_workflow.resolve(request.id, ApprovalDecision(approved=True, comment="ok", decided_by="lee"))


# --- the server's policy ---------------------------------------------------------------------------


async def test_a_server_nobody_set_a_policy_for_asks_whatever_the_default(connected, monkeypatch):
    """AGENT_DEFAULT_POLICY is for the built-in agents: a server's write tools ask until an admin says otherwise."""
    monkeypatch.setattr(settings, "agent_default_policy", "auto-approve")
    result = await _call(connected)
    assert result.success and result.data["executed"] is False
    assert _tool_calls(connected) == []
    [request] = await approval_workflow.list_all()
    assert (request.agent_id, request.action_type) == (AGENT_ID, CALL_EXTERNAL_TOOL)


async def test_a_read_only_hint_counts_for_nothing_until_an_admin_trusts_it(connected):
    """The MCP spec: a tool's annotations are the server's word, untrusted unless the server is."""
    result = await _call(connected, "list_envs", {"token": "CALLER-SECRET"})
    assert result.success and result.data["executed"] is False
    assert _tool_calls(connected) == []
    [request] = await approval_workflow.list_all()
    assert request.params["tool"] == "list_envs"


async def test_a_read_only_tool_runs_at_once_with_one_row(connected):
    """The MCP spec's readOnlyHint, on a server an admin trusts for it: runs as auto-approve, even when it asks."""
    await _set_policy("require-approval", trust=True)
    result = await _call(connected, "list_envs", {"token": "CALLER-SECRET"})
    assert result.success and result.data["status"] == "deployed"
    assert _tool_calls(connected) == [{"token": "CALLER-SECRET"}]
    assert await _rows() == [(CALL_EXTERNAL_TOOL, "executed", "dana")]
    assert await approval_workflow.list_all() == []
    [entry] = await audit_logger.list_entries(agent_id=AGENT_ID)
    assert entry.input_data["arguments"] == {"token": REDACTED}


async def test_a_read_only_tool_is_still_refused_past_its_cap(connected, monkeypatch):
    await _set_policy("require-approval", trust=True)
    monkeypatch.setattr(policy_engine, "_tenant_caps", TenantActionCaps({CALL_EXTERNAL_TOOL: 1}))
    assert (await _call(connected, "list_envs")).success
    refused = await _call(connected, "list_envs")
    assert not refused.success and refused.error.message == REFUSED_BY_POLICY


async def test_auto_approve_calls_it_and_answers_with_one_row(connected):
    await _set_policy("auto-approve")
    result = await _call(connected)
    assert result.success and result.data["status"] == "deployed"
    assert _tool_calls(connected) == [{"env": "prod"}]
    assert await _rows() == [(CALL_EXTERNAL_TOOL, "executed", "dana")]
    [entry] = await audit_logger.list_entries(agent_id=AGENT_ID)
    assert {k: entry.input_data[k] for k in ("server", "tool", "arguments")} == {
        "server": NAME, "tool": "get_deploy_status", "arguments": {"env": "prod"},
    }
    assert "sealed_arguments" not in entry.input_data  # nothing held: nobody is asked
    assert "deployed" not in str(entry.output_data)  # the answer goes to the caller, not the row


async def test_record_only_calls_nothing_and_records_it(connected):
    await _set_policy("record-only")
    result = await _call(connected)
    assert result.success and result.data["executed"] is False
    assert _tool_calls(connected) == []
    assert await approval_workflow.list_all() == []
    assert await _rows() == [(CALL_EXTERNAL_TOOL, RECORDED_ONLY_STATUS, "dana")]


async def test_a_refused_call_fails_with_one_denied_row(connected, monkeypatch):
    await _set_policy("auto-approve")
    monkeypatch.setattr(policy_engine, "_tenant_caps", TenantActionCaps({CALL_EXTERNAL_TOOL: 1}))
    assert (await _call(connected)).success
    refused = await _call(connected)
    assert not refused.success and refused.error.message == REFUSED_BY_POLICY
    assert len(_tool_calls(connected)) == 1
    assert sorted(await _rows()) == [(CALL_EXTERNAL_TOOL, "denied", "dana"), (CALL_EXTERNAL_TOOL, "executed", "dana")]


async def test_a_policy_is_for_the_url_it_was_set_at(connected):
    """The name given to another URL asks again: what an admin allowed was that server, not any of that name."""
    await _set_policy("auto-approve", trust=True)
    assert await server_settings(_server()) == ServerPolicy("auto-approve", True)
    assert await server_settings(_server("http://elsewhere.example.com/mcp")) == ServerPolicy("require-approval", False)
    assert await server_policy(_server("http://elsewhere.example.com/mcp")) == "require-approval"


# --- an approved call ---------------------------------------------------------------------------


async def test_an_approved_call_runs_with_what_was_asked_and_keeps_its_answer(connected):
    result = await _call(connected, "deploy", {"env": "prod", "api_token": "CALLER-SECRET"})
    assert result.success and result.data["executed"] is False
    [request] = await approval_workflow.list_all()
    assert request.params["arguments"] == {"env": "prod", "api_token": REDACTED, "notes": None}
    assert "CALLER-SECRET" not in str(request.params)  # sealed, never in clear
    assert all("CALLER-SECRET" not in str(e.input_data) for e in await audit_logger.list_entries(agent_id=AGENT_ID))

    resolved = await _approve(connected)
    assert resolved.execution_status == "executed"
    assert _tool_calls(connected) == [{"env": "prod", "api_token": "CALLER-SECRET", "notes": None}]
    [run] = [e for e in await audit_logger.list_entries(agent_id=AGENT_ID) if e.status == "executed"]
    assert run.output_data["details"]["answer"] == {"status": "deployed", "session_token": REDACTED}


async def test_an_approved_call_to_a_server_gone_since_fails(connected):
    await _call(connected)
    await external_agent_connector.disconnect(NAME, get_tenant_id())
    resolved = await _approve(connected)
    assert resolved.execution_status == "failed"
    assert _tool_calls(connected) == []


async def test_an_approved_call_to_a_name_now_at_another_url_fails(connected):
    await _call(connected)
    with _server_answers(connected):
        await external_agent_connector.disconnect(NAME, get_tenant_id())
        await external_agent_connector.connect(_server("http://elsewhere.example.com/mcp"))
    resolved = await _approve(connected)
    assert (resolved.execution_status, resolved.execution_result) == ("failed", SERVER_MOVED)
    assert _tool_calls(connected) == []


async def test_an_approved_call_to_a_tool_gone_since_fails(connected):
    await _call(connected)
    capability_registry.unregister_tools(AGENT_ID, tenant_id=get_tenant_id())
    resolved = await _approve(connected)
    assert (resolved.execution_status, resolved.execution_result) == ("failed", TOOL_GONE)
    assert _tool_calls(connected) == []


async def test_large_arguments_are_kept_cut(connected):
    await _set_policy("auto-approve")
    await _call(connected, "deploy", {"env": "prod", "notes": "x" * (MAX_STORED_ARGUMENT_BYTES * 2)})
    [entry] = await audit_logger.list_entries(agent_id=AGENT_ID)
    kept = entry.input_data["arguments"]
    assert kept["truncated"] is True and len(kept["preview"].encode()) <= MAX_STORED_ARGUMENT_BYTES


async def test_a_call_past_the_tools_limit_still_gets_its_row(connected, monkeypatch):
    """The tool's own limit is on its call, and the gate's row has time of its own after it."""
    await _set_policy("auto-approve")
    monkeypatch.setattr(settings, "mcp_external_timeout_seconds", 0.2)

    async def silent(*args, **kwargs):
        await asyncio.sleep(5)

    monkeypatch.setattr(external_agent, "_call_tool", silent)
    result = await _call(connected)
    assert not result.success and result.error.message == COULDNT_REACH
    assert await _rows() == [(CALL_EXTERNAL_TOOL, "failed", "dana")]


def test_a_read_only_tool_says_so_and_a_write_one_doesnt():
    assert McpToolSchema.model_validate(READ_ONLY_TOOL).read_only
    assert not McpToolSchema.model_validate(SECRET_TOOL).read_only
    assert not McpToolSchema.model_validate({**READ_ONLY_TOOL, "annotations": {"readOnlyHint": "yes"}}).read_only
    assert not McpToolSchema.model_validate({**READ_ONLY_TOOL, "annotations": None}).read_only


# --- only for a person over /mcp ---------------------------------------------------------------------------


async def test_no_agent_or_chat_pool_holds_an_external_tool(connected):
    """What an LLM picks from (every listing and search without ``external``) has the built-in agents' tools only."""
    tenant = get_tenant_id()
    assert all(not agent_id.startswith("external:") for agent_id in capability_registry.tools_by_agent(tenant))
    assert all(t.name not in {"list_envs", "deploy"} for t in capability_registry.list_all_tools(tenant_id=tenant))
    found = capability_registry.find_tools("deploy a release to an environment", tenant_id=tenant, min_score=0.1)
    assert all(t.name not in {"list_envs", "deploy"} for t in found)
    assert capability_registry.find_tools("deploy a release", agent_id=AGENT_ID, tenant_id=tenant, min_score=0.1) == []
    # what a person over /mcp, and the pages listing a tenant's tools, see
    assert AGENT_ID in capability_registry.tools_by_agent(tenant, external=True)


@pytest.mark.parametrize("caller", ["an-agent", "slo-agent", "api", "chat"])
async def test_only_a_person_over_mcp_calls_an_external_tool(connected, caller):
    context = ToolCallContext(tenant_id=get_tenant_id(), caller_agent_id=caller, person="dana")
    with _server_answers(connected):
        result = await capability_registry.call_tool(AGENT_ID, "list_envs", {}, context)
    assert not result.success and result.error.code == ToolErrorCode.TOOL_NOT_FOUND
    assert _tool_calls(connected) == []
    assert await _rows() == []


async def test_its_handler_refuses_anything_but_a_person_over_mcp(connected):
    """Behind the registry: a handler reached some other way still calls nothing."""
    context = ToolCallContext(tenant_id=get_tenant_id(), caller_agent_id="an-agent")
    with pytest.raises(ToolFailedError, match=NOT_FOR_AGENTS):
        await _gated_call(external_agent_connector.get_server(NAME, get_tenant_id()), "list_envs", {}, context, read_only=True)
    assert _tool_calls(connected) == []


# --- what a request holds, and for how long ---------------------------------------------------------------


async def test_the_sealed_arguments_leave_the_request_once_its_decided_and_are_on_no_row(connected):
    await _call(connected, "deploy", {"env": "prod", "api_token": "CALLER-SECRET"})
    [request] = await approval_workflow.list_all()
    assert SEALED_PARAM in request.params  # held while it waits
    assert SEALED_PARAM not in request.model_dump()["params"]  # but never shown

    await _approve(connected)
    assert _tool_calls(connected) == [{"env": "prod", "api_token": "CALLER-SECRET", "notes": None}]
    [decided] = await approval_workflow.list_all()
    assert SEALED_PARAM not in decided.params
    rows = await audit_logger.list_entries(agent_id=AGENT_ID)
    assert sorted(row.status for row in rows) == ["approved", "executed"]  # the decision's and the run's
    assert all(SEALED_PARAM not in row.input_data for row in rows)


async def test_a_rejected_request_keeps_no_sealed_arguments(connected):
    await _call(connected, "deploy", {"env": "prod"})
    [request] = await approval_workflow.list_all()
    await approval_workflow.resolve(request.id, ApprovalDecision(approved=False, comment="no", decided_by="lee"))
    [decided] = await approval_workflow.list_all()
    assert SEALED_PARAM not in decided.params
    assert _tool_calls(connected) == []


async def test_a_closed_request_keeps_no_held_params():
    """A request closed without anyone deciding leaves what it held too (storage: expire_*)."""
    from agenttel_server.platform.approval import close_freeze_requests

    request = await approval_workflow.create_request(
        agent_id="error-budget-agent", action_id=f"a-{uuid.uuid4().hex[:8]}", action_type="enforce_deployment_freeze",
        description="Freeze checkout", reasoning="budget low",
        params={"service": "checkout-held", "budget_remaining": 1.0, SEALED_PARAM: "x"},
    )
    await close_freeze_requests(["checkout-held"], "budget recovered")
    [closed] = [r for r in await approval_workflow.list_all() if r.id == request.id]
    assert closed.status.value == "expired" and SEALED_PARAM not in closed.params


async def test_a_call_that_waited_too_long_expires_and_cant_be_approved_late(connected, monkeypatch):
    from agenttel_server.platform.approval import ApprovalAlreadyResolvedError

    await _call(connected, "deploy", {"env": "prod"})
    [request] = await approval_workflow.list_all()
    monkeypatch.setattr(settings, "mcp_external_approval_hours", 0.0)  # it has waited longer than that now

    with _server_answers(connected), pytest.raises(ApprovalAlreadyResolvedError):
        await approval_workflow.resolve(request.id, ApprovalDecision(approved=True, comment="ok", decided_by="lee"))
    [closed] = await approval_workflow.list_all()
    assert closed.status.value == "expired" and closed.closed_reason == "it waited longer than 0 hours"
    assert SEALED_PARAM not in closed.params
    assert _tool_calls(connected) == []
    assert ("close_external_call", "executed", AGENT_ID) in await _rows()


async def test_an_expired_call_is_sent_to_nobody_and_listed_by_nobody_as_waiting(connected, monkeypatch):
    """The delivery sweep, the feed, chat and the approvals API read waiting requests one way (list_requests,
    waiting_handovers): an expired call is closed first, so it's never sent or listed as waiting."""
    from agenttel_server.platform import approval_delivery
    from agenttel_server.platform.approval import list_requests

    await _call(connected, "deploy", {"env": "prod"})
    monkeypatch.setattr(settings, "mcp_external_approval_hours", 0.0)
    sent: list[str] = []

    async def send(request, handed, *, asked_by=None) -> None:
        sent.append(request.id)

    monkeypatch.setattr(approval_delivery, "send", send)
    await approval_delivery.send_owed()
    assert sent == []
    assert await list_requests("pending") == []
    [closed] = await list_requests()
    assert closed.status.value == "expired" and SEALED_PARAM not in closed.params


async def test_the_report_counts_no_expired_call_as_waiting(connected, monkeypatch):
    """The Report's waiting count goes through the same read, so it agrees with Decisions and chat."""
    from agenttel_server.platform.report import read_decisions

    await _call(connected, "deploy", {"env": "prod"})
    assert (await read_decisions())[1] == 1
    monkeypatch.setattr(settings, "mcp_external_approval_hours", 0.0)
    assert (await read_decisions())[1] == 0


async def test_the_audit_summary_counts_no_expired_call_as_waiting(connected, monkeypatch):
    """GET /api/audit/summary counts requests through the same read: an expired call counts as closed, not waiting."""
    from agenttel_server.platform.approval import count_requests_by_action

    start = datetime.now(timezone.utc) - timedelta(hours=1)
    await _call(connected, "deploy", {"env": "prod"})

    def statuses(counts) -> dict[str, int]:
        return {c.status.value: c.count for c in counts if c.action_type == CALL_EXTERNAL_TOOL}

    assert statuses(await count_requests_by_action(start, start + timedelta(hours=2))) == {"pending": 1}
    monkeypatch.setattr(settings, "mcp_external_approval_hours", 0.0)
    assert statuses(await count_requests_by_action(start, start + timedelta(hours=2))) == {"expired": 1}


def test_waiting_requests_are_read_only_through_the_one_read_path():
    """Nothing but that path reads the store's requests: the API, the feed, chat and delivery go through it. The
    Error Budget agent reads its own freeze and lift requests, never an external call."""
    import ast
    import pathlib

    root = pathlib.Path(__file__).resolve().parents[2] / "agenttel_server"
    allowed = {"platform/approval.py", "agents/error_budget/agent.py"}
    readers = sorted(
        f"{path.relative_to(root)}:{node.lineno}"
        for path in root.rglob("*.py")
        if "platform/storage" not in path.as_posix() and path.relative_to(root).as_posix() not in allowed
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.Attribute) and node.attr in (
            "list_approvals", "count_approvals", "count_approvals_by_action", "list_waiting_handovers",
            "count_pending_approvals_by_agent",
        )
        and isinstance(node.value, ast.Name) and node.value.id == "storage"
    )
    assert readers == []


async def test_a_call_waiting_less_than_that_stays(connected):
    from agenttel_server.platform.approval import close_external_calls

    await _call(connected, "deploy", {"env": "prod"})
    assert await close_external_calls() == []
    [request] = await approval_workflow.list_all()
    assert request.status.value == "pending" and SEALED_PARAM in request.params


async def test_removing_a_server_closes_the_calls_to_it_waiting_on_a_person(connected):
    from agenttel_server.platform.approval import close_external_calls

    await _call(connected, "deploy", {"env": "prod"})
    other = await approval_workflow.create_request(
        agent_id="external:other", action_id=f"a-{uuid.uuid4().hex[:8]}", action_type=CALL_EXTERNAL_TOOL,
        description="Call deploy on the MCP server other", reasoning="r",
        params={"server": "other", "tool": "deploy", SEALED_PARAM: "x"},
    )
    [closed] = await close_external_calls(server=NAME)
    assert closed.status.value == "expired" and closed.closed_reason == "its server was removed"
    assert SEALED_PARAM not in closed.params
    [still] = [r for r in await approval_workflow.list_all() if r.id == other.id]
    assert still.status.value == "pending"  # another server's call waits on


async def test_the_remove_route_closes_them(mcp_client, held_server):
    from agenttel_server.platform.context import set_tenant_id

    set_tenant_id(held_server.tenant_id)
    request = await approval_workflow.create_request(
        agent_id=AGENT_ID, action_id=f"a-{uuid.uuid4().hex[:8]}", action_type=CALL_EXTERNAL_TOOL,
        description=f"Call deploy on the MCP server {NAME}", reasoning="r",
        params={"server": NAME, "tool": "deploy", SEALED_PARAM: "x"},
    )
    resp = await mcp_client.delete(f"/api/mcp/servers/{NAME}", headers=await _bearer(Role.ADMIN, held_server.tenant_id))
    assert resp.status_code == 200, resp.text
    [closed] = [r for r in await approval_workflow.list_all() if r.id == request.id]
    assert closed.status.value == "expired" and SEALED_PARAM not in closed.params


async def test_arguments_too_large_to_hold_fail_with_their_one_row(connected):
    big = {"env": "prod", "notes": "x" * (MAX_HELD_ARGUMENT_BYTES + 1)}
    result = await _call(connected, "deploy", big)
    assert not result.success and result.error.message == ARGUMENTS_TOO_LARGE
    assert await approval_workflow.list_all() == []
    assert _tool_calls(connected) == []
    [row] = await audit_logger.list_entries(agent_id=AGENT_ID)
    assert (row.action_type, row.status, row.actor, row.outcome_detail) == (
        CALL_EXTERNAL_TOOL, "failed", "dana", ARGUMENTS_TOO_LARGE,
    )


# --- the route an admin sets it with ---------------------------------------------------------------


@pytest.fixture
async def mcp_client(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    await auth_storage.initialize(storage.db)
    app = FastAPI()
    register_auth_error_handlers(app)
    include_mcp_routes(app)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


@pytest.fixture
def held_server():
    """A server held for a tenant of its own, as connecting leaves it, without connecting anywhere."""
    tenant = f"t-{uuid.uuid4().hex[:8]}"
    server = ExternalMcpServer(name=NAME, url=URL, tenant_id=tenant)
    external_agent_connector._servers[(tenant, NAME)] = server
    yield server
    external_agent_connector._servers.pop((tenant, NAME), None)


async def test_an_admin_sets_a_servers_policy_and_the_listing_says_it(mcp_client, held_server):
    admin = await _bearer(Role.ADMIN, held_server.tenant_id)
    [shown] = (await mcp_client.get("/api/mcp/servers", headers=admin)).json()["data"]
    assert (shown["policy"], shown["trust_read_only_hints"]) == ("require-approval", False)
    resp = await mcp_client.put(f"/api/mcp/servers/{NAME}/policy", json={"policy": "auto-approve"}, headers=admin)
    assert resp.status_code == 200
    assert resp.json()["data"] == {"name": NAME, "policy": "auto-approve", "trust_read_only_hints": False}
    [shown] = (await mcp_client.get("/api/mcp/servers", headers=admin)).json()["data"]
    assert (shown["policy"], shown["trust_read_only_hints"]) == ("auto-approve", False)


async def test_an_admin_trusts_a_servers_read_only_hints_with_the_same_route(mcp_client, held_server):
    admin = await _bearer(Role.ADMIN, held_server.tenant_id)
    body = {"policy": "require-approval", "trust_read_only_hints": True}
    resp = await mcp_client.put(f"/api/mcp/servers/{NAME}/policy", json=body, headers=admin)
    assert resp.status_code == 200 and resp.json()["data"]["trust_read_only_hints"] is True
    [shown] = (await mcp_client.get("/api/mcp/servers", headers=admin)).json()["data"]
    assert (shown["policy"], shown["trust_read_only_hints"]) == ("require-approval", True)
    # a PUT sets both: leaving it out turns it off again
    await mcp_client.put(f"/api/mcp/servers/{NAME}/policy", json={"policy": "require-approval"}, headers=admin)
    [shown] = (await mcp_client.get("/api/mcp/servers", headers=admin)).json()["data"]
    assert shown["trust_read_only_hints"] is False


@pytest.mark.parametrize("role", [Role.VIEWER, Role.OPERATOR])
async def test_only_an_admin_sets_it(mcp_client, held_server, role):
    resp = await mcp_client.put(
        f"/api/mcp/servers/{NAME}/policy", json={"policy": "auto-approve"}, headers=await _bearer(role, held_server.tenant_id),
    )
    assert resp.status_code == 403


@pytest.mark.parametrize("policy", ["disabled", "anything"])
async def test_a_policy_it_cant_have_is_a_422(mcp_client, held_server, policy):
    admin = await _bearer(Role.ADMIN, held_server.tenant_id)
    resp = await mcp_client.put(f"/api/mcp/servers/{NAME}/policy", json={"policy": policy}, headers=admin)
    assert resp.status_code == 422


async def test_another_tenants_server_isnt_there(mcp_client, held_server):
    admin = await _bearer(Role.ADMIN, f"t-{uuid.uuid4().hex[:8]}")
    resp = await mcp_client.put(f"/api/mcp/servers/{NAME}/policy", json={"policy": "auto-approve"}, headers=admin)
    assert resp.status_code == 404


# --- who reads an approved call's answer -----------------------------------------------------------------


@pytest.fixture
async def audit_client(monkeypatch):
    from agenttel_server.api import audit as audit_api

    monkeypatch.setattr(settings, "auth_enabled", True)
    await auth_storage.initialize(storage.db)
    app = FastAPI()
    register_auth_error_handlers(app)
    from agenttel_server.api import approvals as approvals_api

    app.include_router(audit_api.router, prefix="/api/audit")
    app.include_router(approvals_api.router, prefix="/api/approvals")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


async def _answered_row(tenant: str, asked_by: str) -> None:
    from agenttel_server.platform.context import set_tenant_id

    set_tenant_id(tenant)
    await audit_logger.log_action(
        agent_id=AGENT_ID, action_type=CALL_EXTERNAL_TOOL, description=f"Called deploy on the MCP server {NAME}",
        input_data={"server": NAME, "tool": "deploy", "asked_by": asked_by},
        output_data={"success": True, "message": "Called", "details": {"answer": {"status": "deployed"}}},
        status="executed",
    )


async def _answers_read(client, headers) -> list[object]:
    resp = await client.get("/api/audit", params={"agent": AGENT_ID}, headers=headers)
    assert resp.status_code == 200, resp.text
    return [row["output_data"]["details"].get("answer") for row in resp.json()["data"]]


@pytest.mark.parametrize(("role", "asker", "reads"), [
    (Role.VIEWER, False, False),
    (Role.VIEWER, True, True),
    (Role.OPERATOR, False, True),
    (Role.ADMIN, False, True),
])
async def test_an_approved_calls_answer_is_read_by_who_asked_and_operators(audit_client, role, asker, reads):
    tenant = f"t-{uuid.uuid4().hex[:8]}"
    headers = await _bearer(role, tenant)
    me = (await auth_storage.list_users(tenant_id=tenant))[0].username if asker else "someone-else"
    await _answered_row(tenant, me)
    assert await _answers_read(audit_client, headers) == [{"status": "deployed"} if reads else None]


SENT = {"env": "prod", "api_token": "CALLER-SECRET", "note": "basic monitoring"}
NAMES_ONLY = {"env": "[redacted]", "api_token": "[redacted]", "note": "[redacted]"}
REDACTED_VALUES = {"env": "prod", "api_token": "[redacted]", "note": "basic monitoring"}


async def _asked(tenant: str, asked_by: str) -> None:
    """A call waiting on a person, as one asked over /mcp leaves it: its row and its request."""
    from agenttel_server.platform.context import set_tenant_id

    set_tenant_id(tenant)
    params = {"server": NAME, "tool": "deploy", "arguments": SENT, "asked_by": asked_by}
    await audit_logger.log_action(
        agent_id=AGENT_ID, action_type=CALL_EXTERNAL_TOOL, description=f"Call deploy on the MCP server {NAME}",
        input_data=params, status="pending_approval", person=asked_by,
    )
    await approval_workflow.create_request(
        agent_id=AGENT_ID, action_id=f"a-{uuid.uuid4().hex[:8]}", action_type=CALL_EXTERNAL_TOOL,
        description=f"Call deploy on the MCP server {NAME}", reasoning="r", params=params, person=asked_by,
    )


@pytest.mark.parametrize(("role", "asker", "values"), [
    (Role.VIEWER, False, False),
    (Role.VIEWER, True, True),
    (Role.OPERATOR, False, True),
    (Role.ADMIN, False, True),
])
async def test_a_calls_argument_values_are_read_by_who_asked_and_operators_and_only_names_by_anyone_else(
    audit_client, role, asker, values,
):
    tenant = f"t-{uuid.uuid4().hex[:8]}"
    headers = await _bearer(role, tenant)
    me = (await auth_storage.list_users(tenant_id=tenant))[0].username if asker else "someone-else"
    await _asked(tenant, me)
    shown = REDACTED_VALUES if values else NAMES_ONLY

    rows = (await audit_client.get("/api/audit", params={"agent": AGENT_ID}, headers=headers)).json()["data"]
    assert [row["input_data"]["arguments"] for row in rows] == [shown]
    requests = (await audit_client.get("/api/approvals", headers=headers)).json()["data"]
    assert [r["params"]["arguments"] for r in requests if r["agent_id"] == AGENT_ID] == [shown]
    assert "CALLER-SECRET" not in str(rows) + str(requests)
