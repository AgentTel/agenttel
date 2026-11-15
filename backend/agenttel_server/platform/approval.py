"""Approval workflow — queues human approvals and runs what is approved.

    agent: action needs approval ──► create_request (stores the whole action)
    person approves ──► resolve: pending → approved in one UPDATE (only one wins)
                          └─► the owning agent's executor runs the action once, if the request has
                              the params its type needs; one saved without them, as before requests
                              carried params, fails without running
                              └─► execution_status / execution_result on the request
                          └─► a decision row, the person's; run_logged says whether the run wrote its own.
                              It names an SLO the run created, as the run's row does (actions.run_action)
    person rejects  ──► resolve: pending → rejected; nothing runs; a decision row, the person's

Agents register their executor (``register_executor``), with their name and what each of their
action types needs, when they're added to the agent registry, so the platform runs approvals, and
says who asks, without knowing any agent.

    the notice to approvers ──▶ title: the request's own description, as its card in Decisions has it
                                body: "The Error Budget agent is asking for your approval. Risk: high.",
                                or, for a person's own request, "priya is asking for your approval. Risk: medium."
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping
from datetime import datetime, timezone

from ulid import ULID

from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentAction
from agenttel_server.models.approval import ApprovalDecision, ApprovalRequest, ApprovalStatus
from agenttel_server.models.capabilities import ACTION_FAILED_MESSAGE
from agenttel_server.platform.actions import missing_params
from agenttel_server.platform.audit import audit_logger
from agenttel_server.platform.audit_facts import NOT_RUNNING_SUFFIX
from agenttel_server.platform.audit_labels import label_for_actor
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.notifications import inbox_severity, notification_service
from agenttel_server.ws.events import event_bus

logger = logging.getLogger(__name__)

# Runs an approved action and returns it with its outcome (status and result).
ActionExecutor = Callable[[AgentAction], Awaitable[AgentAction]]

_EXECUTORS: dict[str, ActionExecutor] = {}
_NAMES: dict[str, str] = {}
_NEEDS: dict[str, dict[str, tuple[str, ...]]] = {}


def register_executor(
    agent_id: str, executor: ActionExecutor, *, name: str | None = None,
    needs: Mapping[str, Iterable[str]] | None = None,
) -> None:
    """Register what runs ``agent_id``'s approved actions, the agent's name ("Error Budget Agent")
    for the notice its requests send, and the params each of its action types can't run without
    (BaseAgent.action_needs). Re-registering replaces all three."""
    _EXECUTORS[agent_id] = executor
    if name:
        _NAMES[agent_id] = name
    else:
        _NAMES.pop(agent_id, None)
    _NEEDS[agent_id] = {action_type: tuple(keys) for action_type, keys in (needs or {}).items()}


def unregister_executor(agent_id: str) -> None:
    _EXECUTORS.pop(agent_id, None)
    _NAMES.pop(agent_id, None)
    _NEEDS.pop(agent_id, None)


def _asking(agent_id: str, risk_level: str, person: str | None) -> str:
    """Who asks, by the name the audit log's Who column gives them, and the risk: the person who made
    the request ("priya is asking …"), else the agent ("The Error Budget agent is asking …")."""
    if person:
        return f"{label_for_actor('person', person, _NAMES)} is asking for your approval. Risk: {risk_level}."
    return f"The {label_for_actor('agent', agent_id, _NAMES)} is asking for your approval. Risk: {risk_level}."


class ApprovalAlreadyResolvedError(Exception):
    """The request was already approved, rejected or expired."""

    def __init__(self, request: ApprovalRequest) -> None:
        super().__init__(f"Approval {request.id} is already {request.status.value}")
        self.request = request


class ApprovalWorkflow:
    """Routes actions requiring approval to humans."""

    async def create_request(
        self,
        agent_id: str,
        action_id: str,
        action_type: str,
        description: str,
        reasoning: str,
        risk_level: str = "medium",
        params: dict[str, object] | None = None,
        *,
        person: str | None = None,
    ) -> ApprovalRequest:
        """Save a request for a person to decide on, and tell the approvers. ``person``: who asked, when
        a person made the request (through a tool), rather than the agent; the notice names them."""
        request = ApprovalRequest(
            id=str(ULID()),
            agent_id=agent_id,
            action_id=action_id,
            action_type=action_type,
            description=description,
            reasoning=reasoning,
            risk_level=risk_level,
            params=params or {},
        )
        await storage.save_approval(request)
        logger.info("Approval request %s created for %s", request.id, action_type)
        event_data = {
            "approval_id": request.id,
            "action_type": action_type,
            "description": description,
            "risk_level": risk_level,
        }
        try:  # the request is saved and on the Approvals page: telling people can fail without undoing that
            await event_bus.publish(
                "approval_created",
                event_data,
                agent_id=agent_id,
            )
            # Also publish as approval_requested for frontend query invalidation
            await event_bus.publish(
                "approval_requested",
                event_data,
                agent_id=agent_id,
            )

            # Tell the approvers, in the request's own words, as its card in Decisions has them
            await notification_service.send(
                channel_type="in_app",
                recipient="approvers",
                subject=description,
                body=_asking(agent_id, risk_level, person),
                event_type="approval",
                severity=inbox_severity(risk_level),
                link="/approvals",
            )
        except Exception:
            logger.warning("Approval request %s is saved, but telling people about it failed", request.id, exc_info=True)

        return request

    async def resolve(
        self, request_id: str, decision: ApprovalDecision
    ) -> ApprovalRequest | None:
        """Approve or reject a pending request; approving runs its action once.

        Returns None if there's no such request (in the caller's tenant), and
        raises ApprovalAlreadyResolvedError if it isn't pending any more.
        """
        status = ApprovalStatus.APPROVED if decision.approved else ApprovalStatus.REJECTED
        request = await storage.resolve_pending_approval(
            request_id, status, decision.decided_by, datetime.now(timezone.utc),
        )
        if request is None:
            existing = await storage.get_approval(request_id)
            if existing is None:
                return None
            raise ApprovalAlreadyResolvedError(existing)

        logger.info("Approval %s %s by %s", request_id, request.status.value, decision.decided_by)
        output: dict[str, object] = {"approval_id": request.id, "comment": decision.comment}
        named: dict[str, object] = {}
        if decision.approved:
            request, run_logged, missing, named = await self._run(request)
            # False: the run wrote no row of its own, so this row is its only record
            # (the activity counts read it as the run: audit_facts.stands_in_for_run).
            output["run_logged"] = run_logged
            if missing:  # why it didn't run: the params its type needs that the request hasn't got
                output["missing_params"] = missing
        output.update(execution_status=request.execution_status, execution_result=request.execution_result)
        # The person's row (they decided), filed under the agent that asked, so its Activity has it. It names
        # the SLO the run created, as the run's own row does, so the two are listed on that SLO's drill-down.
        await audit_logger.log_action(
            agent_id=request.agent_id,
            action_type=request.action_type,
            description=f"{'Approved' if decision.approved else 'Rejected'} by {decision.decided_by}: {request.description}",
            input_data={**request.params, **named},
            output_data=output,
            status=request.status.value,
            person=decision.decided_by,
            approved_by=decision.decided_by if decision.approved else None,
            outcome_detail=None if decision.approved else f"Rejected by {decision.decided_by}",
        )

        await event_bus.publish(
            "approval_resolved",
            {
                "approval_id": request_id,
                "status": request.status.value,
                "decided_by": decision.decided_by,
                "action_type": request.action_type,
                "execution_status": request.execution_status,
            },
            agent_id=request.agent_id,
        )
        return request

    async def _run(self, request: ApprovalRequest) -> tuple[ApprovalRequest, bool, list[str], dict[str, object]]:
        """Run an approved request's action through its agent and record the outcome.

        Also returns whether the run wrote an audit row of its own: False when there's no
        executor, or the executor wrote nothing (it raised, or returned without logging); the
        params its type needs that the request hasn't got: its handler's (actions.missing_params) and
        its agent's. A request without them isn't run, as one saved before requests carried params:
        its freeze would go on a service with no name. It fails as an action that raises does, and
        nothing asks again because of it: an agent asks anew with a request of its own. And the SLO
        the run named that the request couldn't, one it created (actions.run_action), as {"slo_id": ...}.
        """
        executor = _EXECUTORS.get(request.agent_id)
        run_logged = False
        missing: list[str] = []
        named: dict[str, object] = {}
        action = AgentAction(
            id=request.action_id,
            agent_id=request.agent_id,
            action_type=request.action_type,
            description=request.description,
            params=request.params,
            status="approved",
            tenant_id=get_tenant_id(),
            approved_by=request.resolved_by,
        )
        if executor is None:
            outcome, result = "failed", f"{request.agent_id}{NOT_RUNNING_SUFFIX}"
        elif missing := missing_params(
            request.action_type, request.params, also=_NEEDS.get(request.agent_id, {}).get(request.action_type, ()),
        ):
            logger.warning(
                "Approved action %s (%s) has no %s, so it wasn't run",
                request.action_id, request.action_type, ", ".join(missing),
            )
            outcome, result = "failed", ACTION_FAILED_MESSAGE
        else:
            with audit_logger.counting() as written:
                try:
                    done = await executor(action)
                    outcome = "executed" if done.status == "executed" else "failed"
                    result = done.result or ""
                    created = done.params.get("slo_id")
                    if outcome == "executed" and isinstance(created, str) and created and not request.params.get("slo_id"):
                        named = {"slo_id": created}
                except Exception:
                    logger.exception("Approved action %s (%s) failed", request.action_id, request.action_type)
                    outcome, result = "failed", ACTION_FAILED_MESSAGE
            run_logged = written.rows > 0

        executed_at = datetime.now(timezone.utc)
        await storage.record_approval_execution(request.id, outcome, result, executed_at)
        return request.model_copy(update={
            "execution_status": outcome, "execution_result": result, "executed_at": executed_at,
        }), run_logged, missing, named

    async def list_pending(self) -> list[ApprovalRequest]:
        return await storage.list_approvals(status="pending")

    async def list_all(self) -> list[ApprovalRequest]:
        return await storage.list_approvals()


# Singleton
approval_workflow = ApprovalWorkflow()


# Why a pending freeze request closed: its figures no longer hold.
FREEZE_CLOSED_BUDGET_RECOVERED = "budget recovered"
FREEZE_CLOSED_SLO_CHANGED = "SLO changed"
# Why the Error Budget agent's own request to lift a freeze closed: its budget is red again ({line}: the
# service's red line, "10%"), or the freeze it asked about ended, by itself, by a person, or replaced.
LIFT_CLOSED_BUDGET_LOW = "budget fell to {line} or less"
LIFT_CLOSED_FREEZE_ENDED = "freeze already ended"


async def close_freeze_requests(
    services: Iterable[str], reason: str, *, person: str | None = None,
) -> list[ApprovalRequest]:
    """Close what's waiting on a person about these services, record each (the row saying it was
    asked stays as it is), and tell open approval screens. A late approve gets the same refusal as any
    other closed request. ``person``: who did it, when a person's edit closed it."""
    closed = await storage.expire_freeze_requests(list(services), reason, datetime.now(timezone.utc))
    await _record_closed(
        closed, reason, action_type="close_freeze_request", words="Closed the freeze request on {service}: {reason}", person=person,
    )
    return closed


async def close_lift_requests(approval_ids: Iterable[str], reason: str) -> list[ApprovalRequest]:
    """Close these of the Error Budget agent's own requests to lift a freeze, still waiting on a person
    (they name the freeze they're about), as ``close_freeze_requests`` closes freeze requests. One a
    person asked for through a tool rests on their reason, and stays."""
    closed = await storage.expire_lift_requests(list(approval_ids), reason, datetime.now(timezone.utc))
    await _record_closed(
        closed, reason, action_type="close_lift_request", words="Closed the request to lift the freeze on {service}: {reason}",
    )
    return closed


async def _record_closed(
    closed: Iterable[ApprovalRequest], reason: str, *, action_type: str, words: str, person: str | None = None,
) -> None:
    """A row for each request closed, as its agent's, and word to open approval screens. The row names
    the SLO its request named (slo_id), so an SLO's drill-down lists the close where it lists the request."""
    for approval in closed:
        service = str(approval.params.get("service", ""))
        slo_id = approval.params.get("slo_id")
        try:
            await audit_logger.log_action(
                agent_id=approval.agent_id,
                action_type=action_type,
                description=words.format(service=service, reason=reason),
                input_data={
                    "service": service, "approval_id": approval.id,
                    **({"slo_id": slo_id} if isinstance(slo_id, str) and slo_id else {}),
                },
                output_data={"approval_id": approval.id, "closed_reason": reason},
                status="executed",
                person=person,
                service=service,
            )
        except Exception:
            logger.warning("Failed to record approval %s closed", approval.id, exc_info=True)
        try:
            await event_bus.publish(
                "approval_resolved",
                {
                    "approval_id": approval.id, "status": approval.status.value, "decided_by": None,
                    "action_type": approval.action_type, "execution_status": None,
                    "closed_reason": approval.closed_reason,
                },
                agent_id=approval.agent_id,
            )
        except Exception:
            logger.warning("Failed to announce approval %s closed", approval.id, exc_info=True)
