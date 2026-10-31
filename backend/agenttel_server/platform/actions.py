"""Action gate: every agent action goes through the PolicyEngine before it runs.

    agent tool ──► execute_or_propose(action_type, ...)
                     ├─ PolicyEngine says auto-approve ──► run handler ──► audit log
                     └─ otherwise ──► ApprovalRequest holding the action (platform/approval.py)
                                        ├─ approved (Approvals page or approve_and_execute)
                                        │    ──► the agent's executor ──► run_action ──► handler
                                        └─ rejected ──► nothing runs

Agents own their actions: each one registers a handler per action type with
``register_action_handler``. The gate itself knows no agent.

An action that raises says a fixed sentence: the exception's text can hold a connection string
or the schema's names, so it stays in the log. A tool turns a failed action into an error with
``action_message``, so ``executed: true`` always means it worked. An action a person asked for
through a tool (``context.person``) is recorded as theirs.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from uuid import uuid4

from pydantic import BaseModel, Field

from agenttel_server.models.agent import AgentAction
from agenttel_server.models.capabilities import (
    ACTION_FAILED_MESSAGE,
    ToolCallContext,
    ToolFailedError,
)

logger = logging.getLogger(__name__)

# handler(params, context, service) -> {"success": bool, "message": str, "details"?: dict}
ActionHandler = Callable[[dict, ToolCallContext, str], Awaitable[dict]]

_HANDLERS: dict[str, ActionHandler] = {}


class ActionProposal(BaseModel):
    """Returned when an action requires approval before execution."""
    action_id: str
    action_type: str
    agent_id: str
    service: str = ""
    description: str
    risk_level: str = "medium"
    reversible: bool = True
    params: dict = Field(default_factory=dict)
    status: str = "pending"  # pending, approved, rejected, executed
    created_at: str = ""


class ActionResult(BaseModel):
    """Returned after an action is executed."""
    action_id: str
    action_type: str
    success: bool
    message: str
    details: dict = Field(default_factory=dict)


def register_action_handler(action_type: str, handler: ActionHandler) -> None:
    """Register the function that performs ``action_type``. Re-registering replaces it."""
    _HANDLERS[action_type] = handler


def has_action_handler(action_type: str) -> bool:
    return action_type in _HANDLERS


async def run_action(action: AgentAction) -> AgentAction:
    """Run an approved gate action through its handler, in the current tenant."""
    from agenttel_server.platform.context import get_tenant_id

    context = ToolCallContext(tenant_id=get_tenant_id(), caller_agent_id=action.agent_id)
    result = await _execute_action(
        action.id, action.action_type, action.agent_id, action.params, context,
        action.description, str(action.params.get("service", "")),
    )
    action.status = "executed" if result["success"] else "failed"
    action.result = result["message"]
    action.executed_at = datetime.now(timezone.utc)
    return action


async def execute_or_propose(
    action_type: str,
    agent_id: str,
    params: dict,
    description: str,
    risk_level: str,
    context: ToolCallContext,
    reversible: bool = True,
    service: str = "",
) -> dict:
    """Check PolicyEngine and either execute immediately or create approval proposal.

    Returns dict with:
    - executed=True, result={...} for auto-executed actions
    - executed=False, proposal={ActionProposal} for approval-required actions
    """
    from agenttel_server.platform.policy import PolicyDecision, policy_engine

    action_id = str(uuid4())

    # Build AgentAction for PolicyEngine
    action = AgentAction(
        id=action_id,
        agent_id=agent_id,
        action_type=action_type,
        description=description,
        params=params,
    )

    # Check policy
    try:
        evaluation = policy_engine.evaluate_full(
            action,
            agent_default="require-approval",
            context={"risk_level": risk_level, "service": service},
        )
        decision = evaluation.decision
    except Exception:
        # If PolicyEngine fails, default to require-approval for safety
        decision = "require-approval"

    if decision in ("auto-approve", PolicyDecision.AUTO_APPROVE.value if hasattr(PolicyDecision, 'AUTO_APPROVE') else "auto-approve"):
        # Execute immediately
        result = await _execute_action(action_id, action_type, agent_id, params, context, description, service)
        return {
            "executed": True,
            "result": result,
            "action_id": action_id,
        }
    else:
        # Create approval proposal
        proposal = ActionProposal(
            action_id=action_id,
            action_type=action_type,
            agent_id=agent_id,
            service=service,
            description=description,
            risk_level=risk_level,
            reversible=reversible,
            params=params,
            status="pending",
            created_at=datetime.now(timezone.utc).isoformat(),
        )

        # The approval request holds the whole action, so it survives restarts
        # and approving it (anywhere) runs it.
        from agenttel_server.platform.approval import approval_workflow
        await approval_workflow.create_request(
            agent_id=agent_id,
            action_id=action_id,
            action_type=action_type,
            description=description,
            reasoning=f"{context.person} asked for this: {description}" if context.person else f"{agent_id} proposes: {description}",
            risk_level=risk_level,
            params={**params, "service": service} if service else params,
        )

        return {
            "executed": False,
            "proposal": proposal.model_dump(),
            "action_id": action_id,
        }


def action_message(outcome: dict, awaiting_approval: str) -> str:
    """What a tool says about ``execute_or_propose``'s outcome. ``ToolFailedError`` when the action ran and failed."""
    if not outcome.get("executed"):
        return awaiting_approval
    result = outcome.get("result", {})
    if not result.get("success", False):
        raise ToolFailedError(result.get("message") or ACTION_FAILED_MESSAGE)
    return result.get("message", "")


async def approve_and_execute(action_id: str, user_id: str = "user", comment: str = "Approved") -> dict:
    """Approve a proposed action by its action id; the approval workflow runs it."""
    return await _resolve(action_id, approved=True, user_id=user_id, comment=comment)


async def reject_action(
    action_id: str, reason: str = "", user_id: str = "user", comment: str = "Rejected",
) -> dict:
    """Reject a proposed action by its action id."""
    out = await _resolve(action_id, approved=False, user_id=user_id, comment=reason or comment)
    if out["success"]:
        out = {"success": True, "message": f"Action {action_id} rejected", "reason": reason}
    return out


async def _resolve(action_id: str, *, approved: bool, user_id: str, comment: str) -> dict:
    from agenttel_server.data.storage import storage
    from agenttel_server.models.approval import ApprovalDecision
    from agenttel_server.platform.approval import ApprovalAlreadyResolvedError, approval_workflow

    not_found = {"success": False, "message": f"Action {action_id} not found or already resolved"}
    request = await storage.get_approval_by_action_id(action_id)
    if request is None:
        return not_found
    try:
        resolved = await approval_workflow.resolve(
            request.id, ApprovalDecision(approved=approved, comment=comment, decided_by=user_id),
        )
    except ApprovalAlreadyResolvedError:
        return not_found
    if resolved is None:
        return not_found
    result = {
        "action_id": action_id,
        "action_type": resolved.action_type,
        "success": resolved.execution_status == "executed",
        "message": resolved.execution_result or "",
    }
    return {"success": True, "result": result, "action_id": action_id}


async def _execute_action(
    action_id: str,
    action_type: str,
    agent_id: str,
    params: dict,
    context: ToolCallContext,
    description: str,
    service: str = "",
) -> dict:
    """Execute an action and log it."""
    from agenttel_server.platform.audit import audit_logger

    result = {"action_id": action_id, "action_type": action_type, "success": True, "message": ""}

    try:
        # Execute the actual action based on type
        exec_result = await _do_execute(action_type, agent_id, params, context, service)
        result["success"] = exec_result.get("success", True)
        result["message"] = exec_result.get("message", f"Action {action_type} executed successfully")
        result["details"] = exec_result.get("details", {})
    except Exception as exc:
        result["success"] = False
        result["message"] = ACTION_FAILED_MESSAGE
        logger.warning("Action execution failed: %s", exc, exc_info=True)

    # Audit log
    try:
        await audit_logger.log_action(
            agent_id=agent_id,
            action_type=action_type,
            description=description,
            input_data=params,
            output_data=result,
            status="executed" if result["success"] else "failed",
            person=context.person or None,
        )
    except Exception:
        logger.debug("Audit logging failed", exc_info=True)

    return result


async def _do_execute(
    action_type: str,
    agent_id: str,
    params: dict,
    context: ToolCallContext,
    service: str,
) -> dict:
    """Actually perform the action through the handler its agent registered."""
    handler = _HANDLERS.get(action_type)
    if handler is None:
        return {"success": False, "message": f"Unknown action type: {action_type}"}
    return await handler(params, context, service)
