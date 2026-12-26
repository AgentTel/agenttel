"""What a reader sees of a call to an external MCP server's tool, on its audit rows and its approval request.

    reader                                         arguments            an approved call's answer
    the person who asked, an operator, an admin    values, redacted     shown, redacted
    anyone else                                    names only           left out

Redaction (platform/redaction.py) works by pattern, so it can miss a shape a secret comes in and it can't tell
a secret from the word next to one. So it isn't what keeps a value from a viewer: a viewer sees no value at all.
For the readers who may, it runs again on the way out, over what was redacted when it was stored, so a shape
it learns later is covered on rows written before.
"""

from __future__ import annotations

from collections.abc import Mapping

from agenttel_server.auth.models import ROLE_RANK, Role, UserResponse
from agenttel_server.mcp.external_agent import CALL_EXTERNAL_TOOL
from agenttel_server.platform.redaction import REDACTED, redact

# Where a call keeps what it was asked with (mcp/external_agent.py's params).
ARGUMENTS = "arguments"


def sees_what_was_asked(user: UserResponse, asked_by: object) -> bool:
    """Whether ``user`` reads a call's argument values and its answer: the person who asked, an operator or admin."""
    if ROLE_RANK[user.role] >= ROLE_RANK[Role.OPERATOR]:
        return True
    return isinstance(asked_by, str) and bool(asked_by) and asked_by == user.username


def _names_only(arguments: object) -> object:
    if isinstance(arguments, Mapping):
        return {str(name): REDACTED for name in arguments}
    return REDACTED


def _arguments_shown(params: object, sees: bool) -> object:
    if not isinstance(params, Mapping) or ARGUMENTS not in params:
        return params
    arguments = params[ARGUMENTS]
    return {**params, ARGUMENTS: redact(arguments) if sees else _names_only(arguments)}


def audit_row_shown_to(view: dict[str, object], user: UserResponse) -> dict[str, object]:
    """An audit row as ``user`` reads it. Only a call to an external tool's rows change."""
    if view.get("action_type") != CALL_EXTERNAL_TOOL:
        return view
    asked = view.get("input_data")
    sees = sees_what_was_asked(user, asked.get("asked_by") if isinstance(asked, Mapping) else None)
    shown = {**view, "input_data": _arguments_shown(asked, sees)}
    output = view.get("output_data")
    details = output.get("details") if isinstance(output, Mapping) else None
    if isinstance(output, Mapping) and isinstance(details, Mapping) and "answer" in details:
        if sees:
            shown["output_data"] = {**output, "details": {**details, "answer": redact(details["answer"])}}
        else:
            shown["output_data"] = {**output, "details": {k: v for k, v in details.items() if k != "answer"}}
    return shown


def approval_shown_to(request: dict[str, object], user: UserResponse) -> dict[str, object]:
    """An approval request as ``user`` reads it. Only a call to an external tool's change."""
    if request.get("action_type") != CALL_EXTERNAL_TOOL:
        return request
    params = request.get("params")
    asked_by = params.get("asked_by") if isinstance(params, Mapping) else None  # the call's own, as on its rows
    sees = sees_what_was_asked(user, asked_by or request.get("asked_by"))
    return {**request, "params": _arguments_shown(params, sees)}
