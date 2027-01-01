"""Action gate: every agent action goes through the PolicyEngine before it runs.

Two doors, one engine: an agent's decided action goes through ``gate_action`` (every agent's
``act()`` calls it, and tests/test_action_gate_guard.py fails on one that doesn't); a tool call
goes through ``execute_or_propose``. In both, a type no policy list names is refused. Each holds the gate
open while it decides (platform/gate_scope.py), as an approved request's run does: running an action, asking
a person and an agent action's row refuse outside it, whatever route reached them.

    agent tool ──► execute_or_propose(action_type, ...)   (with the agent's saved policy)
                     ├─ PolicyEngine says auto-approve ──► run handler ──► audit log
                     ├─ the policy can't be read ──► PolicyUnreadableError: the tool call fails, nobody asked
                     ├─ record-only ──► one audit row, outcome skipped; nothing runs, nobody asked
                     ├─ deny or rate-limited ──► one audit row, denied; nothing runs, nobody asked;
                     │                           ActionRefusedError: the tool call fails, "Denied by policy"
                     └─ otherwise ──► ApprovalRequest holding the action (platform/approval.py)
                                        ├─ approved (Approvals page or approve_and_execute)
                                        │    ──► the agent's executor ──► run_action ──► handler
                                        └─ rejected ──► nothing runs
    agent tool, with nothing to act on or a read that failed, before policy
               ──► refuse_action: one audit row, failed, as its run's would be; nothing runs, nobody asked

Agents own their actions: each one registers a handler per action type with
``register_action_handler``, with the params the handler can't run without (``needs=``). The gate
itself knows no agent. An approved request missing one isn't run (platform/approval.py).

An action that raises says a fixed sentence: the exception's text can hold a connection string
or the schema's names, so it stays in the log. A tool turns a failed action into an error with
``action_message``, so ``executed: true`` always means it worked. An action a person asked for
through a tool (``context.person``) is recorded as theirs, and its notice to approvers names them.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol
from uuid import uuid4

from pydantic import BaseModel, Field

from agenttel_server.models.agent import AgentAction, AgentConfig
from agenttel_server.models.approval import AskedAbout
from agenttel_server.models.capabilities import (
    ACTION_FAILED_MESSAGE,
    ToolCallContext,
    ToolFailedError,
)
from agenttel_server.platform.agent_cycle import note_refused
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.gate_scope import (
    OUTSIDE_THE_GATE,
    gate_closed,
    gate_only,
    in_the_gate,
    outside_the_gate,
    refuse_outside,
)

logger = logging.getLogger(__name__)

# handler(params, context, service) -> {"success": bool, "message": str, "details"?: dict, "slo_id"?: str},
# slo_id: the SLO it's about that its params don't name, which its rows name (_execute_action): one it
# created (create_slo), or the one the freeze it lifted named, when no request gave it the one its ask named
# (lift_deploy_freeze)
ActionHandler = Callable[[dict, ToolCallContext, str], Awaitable[dict]]

_HANDLERS: dict[str, ActionHandler] = {}
# The params each handler can't run without, whichever agent's request it runs.
_NEEDS: dict[str, tuple[str, ...]] = {}


class PolicyUnreadableError(ToolFailedError):
    """The agent's saved policy couldn't be read. It may be record-only, where nobody is asked and
    nothing runs, so the gate neither asks nor runs: the tool call fails and its answer says why."""

    def __init__(self, agent_id: str) -> None:
        super().__init__(f"The policy of {agent_id} couldn't be read, so nothing was done and nobody was asked")


# What a tool call the policy refused answers, and what its row reads (platform/audit_facts.py).
REFUSED_BY_POLICY = "Denied by policy"


class ActionRefusedError(ToolFailedError):
    """The policy refused the action, denied or rate-limited: nothing ran and nobody was asked, whoever asked for it.
    The tool call fails with these words, so no caller can read the refusal as waiting for approval, which a tool's
    ``executed: False`` with no proposal would mean."""

    def __init__(self) -> None:
        super().__init__(REFUSED_BY_POLICY)


class GatedAgent(Protocol):
    """What the agents' gate needs of an agent (agents/base.py BaseAgent has it all)."""

    id: str

    @property
    def config(self) -> AgentConfig: ...

    async def record_only(self, action: AgentAction, *, asked: AskedAbout | None = None) -> AgentAction: ...

    def not_done_description(self, action: AgentAction) -> str: ...

    async def unasked_names(self, action: AgentAction, asked: AskedAbout | None = None) -> dict[str, object]: ...

    async def execute(self, action: AgentAction) -> AgentAction: ...


# What an agent's action refused by policy says, denied or rate-limited.
DENIED_RESULT = "Action denied by policy"


@dataclass(frozen=True)
class RefusedBeforePolicy:
    """What an agent's check before policy (gate_action's ``before_policy``) answers when it refuses the action
    itself, with nothing to act on: the one row the gate writes for it, inside the gate, and what the action says.
    Nobody is asked and nothing runs, whatever the policy."""

    status: str
    result: str
    description: str
    output_data: dict[str, object]
    action_type: str | None = None  # the row's type, when it's another's (an override that lifts nothing)
    outcome_detail: str | None = None


async def gate_action(
    agent: GatedAgent,
    action: AgentAction,
    *,
    run: Callable[[AgentAction], Awaitable[AgentAction]] | None = None,
    asked: AskedAbout | None = None,
    risk_level: str = "medium",
    reasoning: str | None = None,
    before_ask: Callable[[AgentAction], Awaitable[None]] | None = None,
    before_policy: Callable[[AgentAction], Awaitable[AskedAbout | RefusedBeforePolicy]] | None = None,
) -> AgentAction:
    """The one way an agent's decided action runs: every agent's ``act()`` ends here.

        before_policy (gate closed) ──▶ refused: one row, written by the gate
          └─ the agent's policy (PolicyEngine.evaluate), then the gate opens for what it decided:
               ├─ record-only ──▶ agent.record_only: one row, skipped
               ├─ deny, rate-limited, a type on no list ──▶ one row, denied
               ├─ require-approval ──▶ before_ask (gate closed), then a request holding it, one row, pending
               └─ auto-approve ──▶ ``run`` (agent.execute), which writes its row

    Nothing runs and nobody is asked unless the policy says so, and each outcome has one audit row. A policy
    that can't be evaluated raises: nothing ran, so the cycle drops the action and gives its stamps back.
    ``run``: what auto-approve runs, when it isn't what an approval runs (agent.execute). ``asked``: what its ask
    is about, read before policy (BaseAgent.ask_slo). ``before_ask``: what the agent does just before asking (a
    stamp a request without its row still needs). ``before_policy``: a check the agent makes before policy: what
    its ask is about, or a RefusedBeforePolicy when there's nothing to act on (the Error Budget agent's override of
    a freeze that isn't on), whose row the gate writes, and then nothing else happens. Both callbacks run with the
    gate closed: what the agent hands the gate can't run, ask or write an action's row through it.
    """
    from agenttel_server.platform.approval import approval_workflow
    from agenttel_server.platform.audit import audit_logger
    from agenttel_server.platform.policy import PolicyDecision, policy_engine

    if before_policy is not None:
        with gate_closed():
            checked = await before_policy(action)
        if isinstance(checked, RefusedBeforePolicy):
            with in_the_gate(agent.id):
                return await _write_refused_before_policy(agent, action, checked)
        asked = checked

    decision = policy_engine.evaluate(action, agent.config.policy)

    if decision == PolicyDecision.RECORD_ONLY:
        with in_the_gate(agent.id):
            return await agent.record_only(action, asked=asked)

    if decision in (PolicyDecision.DENY, PolicyDecision.RATE_LIMITED):
        action.status = "denied"
        action.result = DENIED_RESULT
        note_refused()  # the cycle's outcome is refused (platform/agent_cycle.py)
        with in_the_gate(agent.id):
            # Nobody is asked, so no request keeps the SLO its ask would name: the row names it, as a row only
            # recorded does (unasked_names)
            await audit_logger.log_action(
                agent_id=agent.id,
                action_type=action.action_type,
                description=agent.not_done_description(action),
                input_data={**action.params, **await agent.unasked_names(action, asked)},
                status="denied",
            )
        return action

    if decision == PolicyDecision.REQUIRE_APPROVAL:
        if before_ask is not None:
            with gate_closed():
                await before_ask(action)
        with in_the_gate(agent.id):
            request = await approval_workflow.create_request(
                agent_id=agent.id,
                action_id=action.id,
                action_type=action.action_type,
                description=action.description,
                reasoning=reasoning if reasoning is not None else str(action.params.get("reasoning", action.description)),
                params=action.params,
                risk_level=risk_level,
                asked=asked,
                cycle_id=action.cycle_id,
                worded_by=action.worded_by,
            )
            action.status = "pending_approval"
            action.result = f"Approval request {request.id} created, awaiting human review"
            # The row saying it asked names the SLO its request keeps for its ask (ask_slo), as every row
            # answering it will
            await audit_logger.log_action(
                agent_id=agent.id,
                action_type=action.action_type,
                description=action.description,
                input_data={**action.params, **({"slo_id": request.ask_slo_id} if request.ask_slo_id else {})},
                status="pending_approval",
            )
        return action

    with in_the_gate(agent.id):
        return await (run or agent.execute)(action)


async def _write_refused_before_policy(agent: GatedAgent, action: AgentAction, refused: RefusedBeforePolicy) -> AgentAction:
    from agenttel_server.platform.audit import audit_logger

    action.status, action.result = refused.status, refused.result
    action.executed_at = datetime.now(timezone.utc)
    await audit_logger.log_action(
        agent_id=agent.id,
        action_type=refused.action_type or action.action_type,
        description=refused.description,
        input_data=action.params,
        output_data=refused.output_data,
        status=refused.status,
        outcome_detail=refused.outcome_detail,
    )
    return action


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


def register_action_handler(
    action_type: str, handler: ActionHandler, *, needs: Iterable[str] | None = None,
) -> None:
    """Register the function that performs ``action_type``, and the params it can't run without:
    what it acts on (a freeze's service), and what it says it does (a new SLO's target).
    Re-registering replaces the handler, and its needs when it gives them. A handler changes state for its
    action, so it runs only in the gate (gate_scope.gate_only): one that isn't marked yet is."""
    _HANDLERS[action_type] = gate_only(handler)
    if needs is not None:
        _NEEDS[action_type] = tuple(needs)


def has_action_handler(action_type: str) -> bool:
    return action_type in _HANDLERS


def missing_params(action_type: str, params: Mapping[str, object], also: Iterable[str] = ()) -> list[str]:
    """Of the params ``action_type``'s handler needs, and ``also`` (what the agent asking says the type
    needs), the ones ``params`` hasn't got: left out, null, blank text, or empty. A number is there
    whatever its value."""
    needs = dict.fromkeys((*_NEEDS.get(action_type, ()), *also))
    return [key for key in needs if _blank(params.get(key))]


def _blank(value: object) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, set, dict)):
        return not value
    return False


async def run_action(action: AgentAction, *, handler: ActionHandler | None = None) -> AgentAction:
    """Run an approved gate action through its handler, in the current tenant. Its params name the SLO its
    ask named when its request kept one (approval.py), so its row names it. One that named an SLO its params
    don't, one it created or the one the freeze it lifted named, names it in its params from then on, so the
    person's row of its approval names it too (approval.py). ``handler``: the agent's own for this run, in
    place of the one registered for its type, as when its executor has already done what the request was
    asked about and the handler only records it; its row is the gate's all the same. Outside the gate it runs
    nothing (refused_outside_the_gate)."""
    if outside_the_gate(from_agent_only=False):
        refuse_outside("Running the action", action.agent_id, action.action_type)
        return await refused_outside_the_gate(action)
    context = ToolCallContext(tenant_id=get_tenant_id(), caller_agent_id=action.agent_id)
    result = await _execute_action(
        action.id, action.action_type, action.agent_id, action.params, context,
        action.description, str(action.params.get("service", "")), handler=handler,
    )
    action.status = "executed" if result["success"] else "failed"
    action.result = result["message"]
    action.executed_at = datetime.now(timezone.utc)
    if "slo_id" in result:
        action.params = {**action.params, "slo_id": result["slo_id"]}
    return action


async def refused_outside_the_gate(action: AgentAction) -> AgentAction:
    """An action that would have run outside the gate, in production: it doesn't run, and its one row says so."""
    from agenttel_server.platform.audit import audit_logger

    action.status = "denied"
    action.result = OUTSIDE_THE_GATE
    note_refused()
    await audit_logger.log_outside_the_gate(action.agent_id, action.action_type, action.description, action.params)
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
    *,
    asked: AskedAbout | None = None,
    handler: ActionHandler | None = None,
    policy: str | None = None,
) -> dict:
    """Check PolicyEngine, with the agent's policy for the current tenant (or ``policy``), and execute
    the action, only record it, or create an approval proposal. ``asked``: what its ask is about, read by the
    agent before policy (approval.read_ask): its request keeps that read, and so does its row when it's only
    recorded, rather than reading it again. ``handler``: what runs it now, when policy lets it, in place of the
    one registered for its type (which runs it once a person approves). ``policy``: the policy to evaluate with,
    when the caller has read its own (an external MCP server's, mcp/external_agent.py) instead of the agent's.

    Returns dict with:
    - executed=True, result={...} for auto-executed actions
    - executed=False, recorded_only=True, message=... when the agent's policy is
      record-only: one audit row (outcome skipped), no handler, no approval request
    - executed=False, proposal={ActionProposal} for approval-required actions

    Raises PolicyUnreadableError when the agent's policy can't be read, and ActionRefusedError when the policy
    denies or rate-limits the action: one audit row (status denied), no handler, no approval request. A policy
    engine that raises still asks for approval, or only records under record-only.
    """
    with in_the_gate(agent_id):
        from agenttel_server.models.agent import AgentPolicy
        from agenttel_server.platform.policy import (
            RECORDED_ONLY_RESULT,
            PolicyDecision,
            agent_policy,
            policy_engine,
            records_only,
        )

        action_id = str(uuid4())

        # Build AgentAction for PolicyEngine
        action = AgentAction(
            id=action_id,
            agent_id=agent_id,
            action_type=action_type,
            description=description,
            params=params,
            tenant_id=get_tenant_id(),
        )

        if policy is None:
            try:
                policy = await agent_policy(agent_id)
            except Exception as exc:
                logger.warning("Couldn't read the policy of %s for %s", agent_id, action_type, exc_info=True)
                raise PolicyUnreadableError(agent_id) from exc

        # Check policy
        try:
            evaluation = policy_engine.evaluate_full(
                action,
                agent_default=policy,
                context={"risk_level": risk_level, "service": service},
            )
            decision = evaluation.decision
        except Exception:
            # If PolicyEngine fails, default to require-approval for safety. Under record-only nobody
            # is asked, whatever else fails.
            logger.warning("Policy check failed for %s; asking for approval", action_type, exc_info=True)
            decision = (
                PolicyDecision.RECORD_ONLY.value if records_only(action_type, policy, agent_id)
                else AgentPolicy.REQUIRE_APPROVAL.value
            )

        if decision in (PolicyDecision.DENY.value, PolicyDecision.RATE_LIMITED.value):
            await _refused_row(
                action_type, agent_id, params, description, service, person=context.person or None, asked=asked,
            )
            raise ActionRefusedError
        if decision == PolicyDecision.RECORD_ONLY.value:
            await record_action_only(
                action_id, action_type, agent_id, params, description, service, person=context.person or None,
                asked=asked,
            )
            return {
                "executed": False,
                "recorded_only": True,
                "message": RECORDED_ONLY_RESULT,
                "action_id": action_id,
            }
        if decision == PolicyDecision.AUTO_APPROVE.value:
            # Execute immediately
            result = await _execute_action(
                action_id, action_type, agent_id, params, context, description, service, handler=handler,
            )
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
                person=context.person or None,
                asked=asked,
            )

            return {
                "executed": False,
                "proposal": proposal.model_dump(),
                "action_id": action_id,
            }


async def refuse_action(
    action_type: str,
    agent_id: str,
    params: dict,
    description: str,
    context: ToolCallContext,
    message: str,
    service: str = "",
) -> None:
    """An action its agent refuses before policy, as there's nothing for it to act on, or what it would act on
    can't be read: nobody is asked and nothing runs, whatever the policy. Its one row is the row a run that did
    nothing writes (_execute_action), failed, with ``message`` as why, the person's when a person asked for it,
    and the tool answers an error with the same words (ToolFailedError), as for a run that failed."""

    with in_the_gate(agent_id):
        async def refused(_params: dict, _context: ToolCallContext, _service: str) -> dict:
            return {"success": False, "message": message}

        await _execute_action(str(uuid4()), action_type, agent_id, params, context, description, service, handler=refused)


async def recorded_if_record_only(
    agent: GatedAgent | str, action: AgentAction, *, policy: str | None = None, service: str = "",
) -> bool:
    """The gate's record-only branch for an action an agent decides outside act(), such as an alert it sends as an
    event from its cycle or from an event it was sent: where the policy only records the action
    (policy.records_only), its one "would have" row, written in the gate, and True. Otherwise nothing, and False:
    the agent goes on as it would. The policy decides here, not the agent, so no agent writes a would-have row its
    policy didn't call for. ``agent``: the agent, whose policy is its config's, or, for code that acts for an agent
    without holding it, the agent's id and the ``policy`` it read for the current tenant."""
    from agenttel_server.platform.policy import records_only

    agent_id = agent if isinstance(agent, str) else agent.id
    agent_policy = policy if policy is not None else (agent.config.policy if not isinstance(agent, str) else None)
    if agent_policy is None:
        raise ValueError("recorded_if_record_only needs the policy of an agent given by its id")
    if not records_only(action.action_type, agent_policy, agent_id):
        return False
    with in_the_gate(agent_id):
        if isinstance(agent, str):
            await record_action_only(
                action.id, action.action_type, agent_id, action.params, action.description,
                service or str(action.params.get("service", "")),
            )
        else:
            await agent.record_only(action)
    return True


def action_message(outcome: dict, awaiting_approval: str) -> str:
    """What a tool says about ``execute_or_propose``'s outcome: the action's own message when it
    ran, the record-only one when it was only recorded, else ``awaiting_approval``.
    ``ToolFailedError`` when the action ran and failed."""
    if outcome.get("recorded_only"):
        return str(outcome.get("message", ""))
    if not outcome.get("executed"):
        return awaiting_approval
    result = outcome.get("result", {})
    if not result.get("success", False):
        raise ToolFailedError(result.get("message") or ACTION_FAILED_MESSAGE)
    return result.get("message", "")


async def record_action_only(
    action_id: str, action_type: str, agent_id: str, params: dict, description: str, service: str,
    *,
    person: str | None = None,
    asked: AskedAbout | None = None,
) -> None:
    """The one audit row of an action the agent only recorded: the params a real run
    records, outcome skipped. ``person`` when a person asked for it: the row is theirs, about the agent.
    Nobody is asked, so no request keeps the SLO its ask would name: the row names it, read as it's written
    through the agent's registered hook, the read its request's ask would go through (approval.asked_about),
    or ``asked``, the read the agent made before policy, as a lift through the Error Budget agent's tool names
    the SLO of the freeze on its service."""
    from agenttel_server.models.agent import RECORDED_ONLY_STATUS
    from agenttel_server.platform.policy import RECORDED_ONLY_RESULT

    await _unasked_row(
        action_type, agent_id, params, description, service, RECORDED_ONLY_STATUS,
        {"action_id": action_id, "result": RECORDED_ONLY_RESULT}, person=person, asked=asked,
    )


async def _refused_row(
    action_type: str, agent_id: str, params: dict, description: str, service: str,
    *,
    person: str | None,
    asked: AskedAbout | None,
) -> None:
    """The one audit row of an action the policy refused, denied or rate-limited: status denied, which reads
    "Tried to …", "Denied by policy", with no output, as the agents' own refusals have none. A row that can't be
    written is logged, and the refusal stands."""
    note_refused()
    try:
        await _unasked_row(
            action_type, agent_id, params, description, service, "denied", {}, person=person, asked=asked,
        )
    except Exception:
        logger.warning("Couldn't write the row of %s that %s's policy refused", action_type, agent_id, exc_info=True)


async def _unasked_row(
    action_type: str, agent_id: str, params: dict, description: str, service: str, status: str,
    output_data: dict[str, object],
    *,
    person: str | None,
    asked: AskedAbout | None,
) -> None:
    """The one row of an action nobody is asked about, only recorded or refused by policy, with the params a real
    run records. Nobody is asked, so no request keeps the SLO its ask would name: the row names it (record_action_only
    says how it's read)."""
    from agenttel_server.platform.approval import asked_about
    from agenttel_server.platform.audit import audit_logger

    if asked is None:
        asked = await asked_about(agent_id, action_type, params)
    await audit_logger.log_action(
        agent_id=agent_id,
        action_type=action_type,
        description=description,
        input_data={**params, **({"slo_id": asked.slo_id} if asked.slo_id else {})},
        output_data=output_data,
        status=status,
        person=person,
        service=service or None,
    )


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
    *,
    handler: ActionHandler | None = None,
) -> dict:
    """Execute an action and log it. A handler whose run is about an SLO its params don't name says which
    (``slo_id``): one it created, which wasn't there yet, or the one the freeze it lifted named, when no
    request gave it the one its ask named. The row names it where a row about an SLO does (input_data.slo_id,
    which an SLO's drill-down reads), so it's listed on that SLO's chart and no other. The result carries it
    too, for the person's row when a person approved it (``run_action``), which is listed on that chart as
    well."""
    from agenttel_server.platform.audit import audit_logger

    result = {"action_id": action_id, "action_type": action_type, "success": True, "message": ""}
    created: dict[str, object] = {}

    try:
        # Execute the actual action based on type
        exec_result = await _do_execute(action_type, agent_id, params, context, service, handler=handler)
        result["success"] = exec_result.get("success", True)
        result["message"] = exec_result.get("message", f"Action {action_type} executed successfully")
        result["details"] = exec_result.get("details", {})
        slo_id = exec_result.get("slo_id")
        if result["success"] and isinstance(slo_id, str) and slo_id and not params.get("slo_id"):
            created = {"slo_id": slo_id}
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
            input_data={**params, **created},
            output_data=result,
            status="executed" if result["success"] else "failed",
            person=context.person or None,
        )
    except Exception:
        logger.debug("Audit logging failed", exc_info=True)

    return {**result, **created}


async def _do_execute(
    action_type: str,
    agent_id: str,
    params: dict,
    context: ToolCallContext,
    service: str,
    *,
    handler: ActionHandler | None = None,
) -> dict:
    """Actually perform the action through the handler its agent registered, or the one it gave for this run."""
    handler = handler or _HANDLERS.get(action_type)
    if handler is None:
        return {"success": False, "message": f"Unknown action type: {action_type}"}
    return await handler(params, context, service)
