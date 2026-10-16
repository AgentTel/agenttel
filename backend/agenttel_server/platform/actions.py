"""Action gate: every agent action goes through the PolicyEngine before it runs.

    agent tool ──► execute_or_propose(action_type, ...)
                     ├─ PolicyEngine says auto-approve ──► run handler ──► audit log
                     └─ otherwise ──► pending proposal + ApprovalRequest
                                        ├─ approve_and_execute ──► run handler ──► audit log
                                        └─ reject_action ──► dropped

Agents own their actions: each one registers a handler per action type with
``register_action_handler``. The gate itself knows no agent.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from uuid import uuid4

from pydantic import BaseModel, Field

from agenttel_server.models.agent import AgentAction
from agenttel_server.models.capabilities import ToolCallContext

logger = logging.getLogger(__name__)

# handler(params, context, service) -> {"success": bool, "message": str, "details"?: dict}
ActionHandler = Callable[[dict, ToolCallContext, str], Awaitable[dict]]

_HANDLERS: dict[str, ActionHandler] = {}

# In-memory store for pending action proposals (production would use DB)
_pending_actions: dict[str, dict] = {}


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

        # Store pending action
        _pending_actions[action_id] = {
            "proposal": proposal.model_dump(),
            "context": {"tenant_id": context.tenant_id, "caller_agent_id": context.caller_agent_id},
        }

        # Create approval request in the workflow
        try:
            from agenttel_server.platform.approval import approval_workflow
            await approval_workflow.create_request(
                agent_id=agent_id,
                action_id=action_id,
                action_type=action_type,
                description=description,
                reasoning=f"{agent_id} proposes: {description}",
                risk_level=risk_level,
            )
        except Exception:
            logger.debug("Approval request creation failed", exc_info=True)

        return {
            "executed": False,
            "proposal": proposal.model_dump(),
            "action_id": action_id,
        }


async def approve_and_execute(action_id: str, user_id: str = "user", comment: str = "Approved") -> dict:
    """Approve a pending action and execute it."""
    pending = _pending_actions.get(action_id)
    if not pending:
        return {"success": False, "message": f"Action {action_id} not found or already resolved"}

    proposal = pending["proposal"]
    ctx_data = pending["context"]

    context = ToolCallContext(
        tenant_id=ctx_data["tenant_id"],
        caller_agent_id=ctx_data.get("caller_agent_id", "api"),
    )

    # Resolve approval in workflow
    try:
        from agenttel_server.models.approval import ApprovalDecision
        from agenttel_server.platform.approval import approval_workflow
        await approval_workflow.resolve(
            action_id,
            ApprovalDecision(approved=True, comment=comment, decided_by=user_id),
        )
    except Exception:
        logger.debug("Approval resolution failed", exc_info=True)

    # Execute
    result = await _execute_action(
        action_id,
        proposal["action_type"],
        proposal["agent_id"],
        proposal["params"],
        context,
        proposal["description"],
        proposal.get("service", ""),
    )

    # Clean up
    _pending_actions.pop(action_id, None)

    return {"success": True, "result": result, "action_id": action_id}


async def reject_action(
    action_id: str, reason: str = "", user_id: str = "user", comment: str = "Rejected",
) -> dict:
    """Reject a pending action."""
    pending = _pending_actions.pop(action_id, None)
    if not pending:
        return {"success": False, "message": f"Action {action_id} not found or already resolved"}

    # Resolve approval as rejected
    try:
        from agenttel_server.models.approval import ApprovalDecision
        from agenttel_server.platform.approval import approval_workflow
        await approval_workflow.resolve(
            action_id,
            ApprovalDecision(approved=False, comment=reason or comment, decided_by=user_id),
        )
    except Exception:
        logger.debug("Approval rejection failed", exc_info=True)

    return {"success": True, "message": f"Action {action_id} rejected", "reason": reason}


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
        result["message"] = f"Action failed: {exc}"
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
