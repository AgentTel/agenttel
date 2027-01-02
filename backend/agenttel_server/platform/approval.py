"""Approval workflow — queues human approvals and runs what is approved.

    agent: action needs approval ──► create_request (stores the whole action, and ask_slo_id and
                                     ask_freeze_id: the SLO its ask names that its params don't, and
                                     the freeze it's about, read once, together, as it's asked, or
                                     given as the agent read them before policy)
    person approves ──► resolve: pending → approved in one UPDATE (only one wins)
                          └─► the owning agent's executor runs the action once, if the request has
                              the params its type needs; one saved without them, as before requests
                              carried params, fails without running. Its params name ask_slo_id, so
                              its row does, whatever it did; it's handed ask_freeze_id beside them
                              (AgentAction.ask_freeze_id), and lifts that freeze or nothing
                              └─► execution_status / execution_result on the request
                              └─► cancelled mid-run, before its outcome is saved: "unknown", there and then
                          └─► no outcome saved (killed mid-run, or the write failed): the approval sweep
                              (approval_delivery.py) marks it "unknown" once it's older than
                              APPROVAL_OUTCOME_UNKNOWN_MINUTES (mark_outcomes_unknown), with a row and
                              approval_resolved. It may have happened or not, so nothing runs it again
                          └─► a decision row, the person's; run_logged says whether the run wrote its own.
                              It names ask_slo_id, else an SLO the run named that the request couldn't,
                              as the run's row does: one it created (actions.run_action), or, for a
                              request with no ask_slo_id, the one the freeze it lifted named (_run)
    person rejects  ──► resolve: pending → rejected; nothing runs; a decision row, the person's,
                        naming ask_slo_id
    nobody decides  ──► close_freeze_requests / close_lift_requests: pending → expired; a close row,
                        the agent's, naming the SLO its params name, else ask_slo_id. A request to
                        lift a freeze closes once the freeze it names, in its params or ask_freeze_id,
                        has ended (the Error Budget agent decides it)

So every row of a request, its ask's, each answer's, its run's and its close's, names the SLO its ask
named, read once, and an SLO's drill-down lists them together.

Agents register their executor (``register_executor``), with their name, what each of their
action types needs and what their asks name, when they're added to the agent registry, so the
platform runs approvals, and says who asks, without knowing any agent.

    the notice to approvers ──▶ the bell and every channel the tenant has on, whatever the risk; one that fails is
                                tried again while the request waits (approval_delivery.py)
                                title: the request's own description, as its card in Decisions has it
                                body: "The Error Budget agent is asking for your approval. Risk: high.",
                                or, for a person's own request, "priya is asking for your approval. Risk: medium."
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

from ulid import ULID

from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentAction
from agenttel_server.models.approval import (
    OUTCOME_UNKNOWN_RESULT,
    ApprovalCount,
    ApprovalDecision,
    ApprovalRequest,
    ApprovalStatus,
    AskedAbout,
    ExecutionOutcome,
    WaitingHandover,
)
from agenttel_server.models.capabilities import ACTION_FAILED_MESSAGE
from agenttel_server.models.explanation import WordedBy
from agenttel_server.platform.actions import ActionRefusedError, missing_params
from agenttel_server.platform.agent_cycle import current_cycle_id, rows_of_cycle
from agenttel_server.platform.audit import audit_logger
from agenttel_server.platform.audit_facts import NOT_RUNNING_SUFFIX
from agenttel_server.platform.audit_labels import label_for_actor
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.gate_scope import in_the_gate, outside_the_gate, refuse_outside
from agenttel_server.ws.events import event_bus

logger = logging.getLogger(__name__)

# Runs an approved action and returns it with its outcome (status and result).
ActionExecutor = Callable[[AgentAction], Awaitable[AgentAction]]
# What an ask of an agent's is about that its params don't name, from its action type and params, read as it's
# asked (BaseAgent.ask_slo): the SLO it names and the freeze it's about; None for neither, and for a read that
# fails. One that raises, or gives anything else, names neither all the same (read_ask), so the ask goes ahead.
AskSlo = Callable[[str, Mapping[str, object]], Awaitable[AskedAbout | None]]

_EXECUTORS: dict[str, ActionExecutor] = {}
_NAMES: dict[str, str] = {}
_NEEDS: dict[str, dict[str, tuple[str, ...]]] = {}
_ASK_SLOS: dict[str, AskSlo] = {}


def register_executor(
    agent_id: str, executor: ActionExecutor, *, name: str | None = None,
    needs: Mapping[str, Iterable[str]] | None = None, ask_slo: AskSlo | None = None,
) -> None:
    """Register what runs ``agent_id``'s approved actions, the agent's name ("Error Budget Agent")
    for the notice its requests send, the params each of its action types can't run without
    (BaseAgent.action_needs), and what its asks name (BaseAgent.ask_slo). Re-registering replaces
    all four."""
    _EXECUTORS[agent_id] = executor
    if name:
        _NAMES[agent_id] = name
    else:
        _NAMES.pop(agent_id, None)
    _NEEDS[agent_id] = {action_type: tuple(keys) for action_type, keys in (needs or {}).items()}
    if ask_slo is not None:
        _ASK_SLOS[agent_id] = ask_slo
    else:
        _ASK_SLOS.pop(agent_id, None)


def unregister_executor(agent_id: str) -> None:
    _EXECUTORS.pop(agent_id, None)
    _NAMES.pop(agent_id, None)
    _NEEDS.pop(agent_id, None)
    _ASK_SLOS.pop(agent_id, None)


async def read_ask(
    ask_slo: AskSlo | None, agent_id: str, action_type: str, params: Mapping[str, object],
) -> AskedAbout:
    """What ``agent_id`` says an ask of its is about that its params don't name (its ``ask_slo``), read once: the
    SLO and the freeze, from one read. A request keeps both (create_request); the row of an ask nobody is asked,
    only recorded or refused by policy, names the SLO, read as it's written (BaseAgent.record_only, the gate's
    record_action_only), so the two can't drift. An agent can read it before policy, as the Error Budget agent
    reads a person's override or lift through a tool, and give that read to the request and the row instead.
    Params that name an SLO name the request's, so no SLO is kept beside them, but the freeze is all the same:
    what an approval lifts doesn't hang on how its ask was named. Neither when the agent says none, and when its
    hook raises or gives anything but an AskedAbout: that's logged, and ``read_failed`` says so; the request or
    the row is written all the same, keeping neither, as one written before requests kept them, unless the
    agent refuses an ask it couldn't read."""
    if ask_slo is None:
        return AskedAbout()
    try:
        asked = await ask_slo(action_type, params)
    except Exception:
        logger.warning("Failed to read the SLO %s's request (%s) names; it keeps none", agent_id, action_type, exc_info=True)
        return AskedAbout(read_failed=True)
    if asked is not None and not isinstance(asked, AskedAbout):
        logger.warning("%s named no SLO id for its request (%s): %r; it keeps none", agent_id, action_type, asked)
        return AskedAbout(read_failed=True)
    if asked is None:
        return AskedAbout()
    # An id is a non-empty string: a blank one is none
    return AskedAbout(
        slo_id=None if params.get("slo_id") else asked.slo_id or None, freeze_id=asked.freeze_id or None,
        read_failed=asked.read_failed,
    )


async def asked_about(agent_id: str, action_type: str, params: Mapping[str, object]) -> AskedAbout:
    """read_ask through the hook ``agent_id`` registered (register_executor's ``ask_slo``), for the platform, which
    knows no agent: create_request, and the gate's row of an action it only records."""
    return await read_ask(_ASK_SLOS.get(agent_id), agent_id, action_type, params)


def _ask_named(request: ApprovalRequest) -> dict[str, object]:
    """The SLO its ask named that its params don't, as the rows answering it and its run's name it."""
    if request.ask_slo_id and not request.params.get("slo_id"):
        return {"slo_id": request.ask_slo_id}
    return {}


def asking(agent_id: str, risk_level: str, person: str | None) -> str:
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
        asked: AskedAbout | None = None,
        cycle_id: str | None = None,
        worded_by: WordedBy | None = None,
    ) -> ApprovalRequest:
        """Save a request for a person to decide on, and tell the approvers, in the app and on every channel
        that's on (approval_delivery.py). ``person``: who asked, when a person made the request (through a tool),
        rather than the agent; the notice names them. Its
        ask_slo_id and ask_freeze_id are what the agent says its ask names and is about (register_executor's
        ``ask_slo``): read once, here, together (asked_about), and the row saying it was asked names the SLO from
        the request. ``asked``: that read, made already by the agent before policy (read_ask), kept as it is and
        not read again, so what the agent checked and what the request keeps are one read. Params that name an SLO
        keep no other beside them, but the freeze all the same. A read that fails keeps neither, and the request is
        saved all the same. From an agent's own code, asking is the gate's: outside it, nobody is asked
        (platform/gate_scope.py), and in production the action is refused with one row saying so."""
        params = params or {}
        if outside_the_gate(from_agent_only=True):
            refuse_outside("Asking a person", agent_id, action_type)
            await audit_logger.log_outside_the_gate(agent_id, action_type, description, params)
            raise ActionRefusedError()
        if asked is None:
            asked = await asked_about(agent_id, action_type, params)
        request = ApprovalRequest(
            id=str(ULID()),
            agent_id=agent_id,
            action_id=action_id,
            action_type=action_type,
            description=description,
            reasoning=reasoning,
            risk_level=risk_level,
            params=params,
            ask_slo_id=asked.slo_id,
            ask_freeze_id=asked.freeze_id,
            cycle_id=cycle_id or current_cycle_id(),
            worded_by=worded_by,
        )
        await storage.save_approval(request, asked_by=person, handed={})  # {}: nobody has it yet, and everyone is owed it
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
            from agenttel_server.platform import approval_delivery  # it takes who asks from here

            await approval_delivery.send(request, {}, asked_by=person)
        except Exception as exc:  # only the type: an error reading a channel can quote its config
            logger.warning("Approval request %s is saved, but telling people about it failed: %s", request.id, type(exc).__name__)

        return request

    async def resolve(
        self, request_id: str, decision: ApprovalDecision
    ) -> ApprovalRequest | None:
        """Approve or reject a pending request; approving runs its action once.

        Returns None if there's no such request (in the caller's tenant), and
        raises ApprovalAlreadyResolvedError if it isn't pending any more.
        """
        status = ApprovalStatus.APPROVED if decision.approved else ApprovalStatus.REJECTED
        await close_external_calls()  # one that waited too long is closed now, not approved late
        request = await storage.resolve_pending_approval(
            request_id, status, decision.decided_by, datetime.now(timezone.utc),
        )
        if request is None:
            existing = await storage.get_approval(request_id)
            if existing is None:
                return None
            raise ApprovalAlreadyResolvedError(existing)

        logger.info("Approval %s %s by %s", request_id, request.status.value, decision.decided_by)
        with rows_of_cycle(request.cycle_id):  # the decision's row and the run's join the cycle that asked
            return await self._decided(request, decision)

    async def _decided(self, request: ApprovalRequest, decision: ApprovalDecision) -> ApprovalRequest:
        """A request a person just decided on: run it if approved, and write the person's row."""
        request_id = request.id
        output: dict[str, object] = {"approval_id": request.id, "comment": decision.comment}
        named = _ask_named(request)
        if decision.approved:
            request, run_logged, missing, named = await self._run(request)
            # False: the run wrote no row of its own, so this row is its only record
            # (the activity counts read it as the run: audit_facts.stands_in_for_run).
            output["run_logged"] = run_logged
            if missing:  # why it didn't run: the params its type needs that the request hasn't got
                output["missing_params"] = missing
        output.update(execution_status=request.execution_status, execution_result=request.execution_result)
        # The person's row (they decided), filed under the agent that asked, so its Activity has it. It names
        # the SLO its ask named, or the one the run named, as the run's own row does, so they're listed on that
        # SLO's drill-down with the ask.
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
        the person's row names, as {"slo_id": ...}. The one its ask named (ask_slo_id): the run is given
        it in its params, so its row names it too, whatever it did, and nothing reads it again. The freeze its
        ask was about (ask_freeze_id) is handed to the run beside its params, as AgentAction.ask_freeze_id, so it
        lifts that freeze or nothing without reading the request again. Else one
        the run named that the request couldn't, from its params as the run left them, once it ran: one
        it created (actions.run_action), or the one the freeze it lifted named, read once it lifted, for
        a request that kept none, as one saved before requests kept their ask's (execute_lift_freeze,
        actions.run_action).
        """
        executor = _EXECUTORS.get(request.agent_id)
        run_logged = False
        missing: list[str] = []
        named = _ask_named(request)
        action = AgentAction(
            id=request.action_id,
            agent_id=request.agent_id,
            action_type=request.action_type,
            description=request.description,
            params={**request.params, **named},
            status="approved",
            tenant_id=get_tenant_id(),
            approved_by=request.resolved_by,
            ask_freeze_id=request.ask_freeze_id,
            cycle_id=request.cycle_id,
            worded_by=request.worded_by,
        )
        try:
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
                # An approved request's run is the gate's second half: what the person approved runs through it
                with audit_logger.counting() as written, in_the_gate(request.agent_id):
                    try:
                        done = await executor(action)
                        outcome = "executed" if done.status == "executed" else "failed"
                        result = done.result or ""
                        its_slo = done.params.get("slo_id")
                        if (
                            not named and outcome == "executed" and isinstance(its_slo, str) and its_slo
                            and not request.params.get("slo_id")
                        ):
                            named = {"slo_id": its_slo}
                    except Exception:
                        logger.exception("Approved action %s (%s) failed", request.action_id, request.action_type)
                        outcome, result = "failed", ACTION_FAILED_MESSAGE
                run_logged = written.rows > 0

            executed_at = datetime.now(timezone.utc)
            await storage.record_approval_execution(request.id, outcome, result, executed_at)
        except asyncio.CancelledError:
            # Cancelled before its outcome was saved: whether it happened isn't known. Say so now, where it can be
            # said, rather than leave it to the sweep, and let the cancel go on.
            await _unknown_on_cancel(request.id)
            raise
        return request.model_copy(update={  # model_copy doesn't validate, so the outcome goes in as its enum
            "execution_status": ExecutionOutcome(outcome), "execution_result": result, "executed_at": executed_at,
        }), run_logged, missing, named

    async def list_pending(self) -> list[ApprovalRequest]:
        return await list_requests("pending")

    async def list_all(self) -> list[ApprovalRequest]:
        return await list_requests()


async def list_requests(status: str | None = None, **filters: Any) -> list[ApprovalRequest]:
    """The one read of the current tenant's requests (storage.list_approvals, with its filters): a call to an
    external tool that waited too long is closed first (close_external_calls), so it's never listed, sent or
    decided as waiting. The approvals API, the feed, chat and the workflow read through here."""
    await close_external_calls()
    return await storage.list_approvals(status, **filters)


async def count_requests(status: str | None = None, **filters: Any) -> int:
    """How many of the current tenant's requests there are (storage.count_approvals, with its filters), counted as
    list_requests reads them: an expired call to an external tool is closed first, so it's never counted as
    waiting. The Report and the approvals API count through here, so they agree with Decisions."""
    await close_external_calls()
    return await storage.count_approvals(status=status, **filters)


async def count_requests_by_action(start: datetime, end: datetime) -> list[ApprovalCount]:
    """The current tenant's requests created in [start, end), by agent, action type and status now
    (storage.count_approvals_by_action), counted as list_requests reads them: an expired call to an external tool
    is closed first, so the audit summary never counts it as waiting."""
    await close_external_calls()
    return await storage.count_approvals_by_action(start, end)


async def pending_by_agent() -> dict[str, int]:
    """The current tenant's requests waiting for a person, by agent (storage.count_pending_approvals_by_agent),
    counted as list_requests reads them: an expired call to an external tool is closed first."""
    await close_external_calls()
    return await storage.count_pending_approvals_by_agent()


async def waiting_handovers() -> list[WaitingHandover]:
    """The requests still waiting on a person, with who has each (storage.list_waiting_handovers), read as
    list_requests reads them: an expired call to an external tool is closed first, so it's sent to nobody."""
    await close_external_calls()
    return await storage.list_waiting_handovers()


# Singleton
approval_workflow = ApprovalWorkflow()


# Approving ran nothing before 21 Oct 2026, so a request approved before then never had an outcome to save, and
# isn't one whose run was cut short.
RUNS_RECORDED_SINCE = datetime(2026, 10, 21, tzinfo=timezone.utc)
_marking: set[asyncio.Task[list[ApprovalRequest]]] = set()  # the only reference to each


async def mark_outcomes_unknown() -> list[ApprovalRequest]:
    """The current tenant's approved requests whose run saved no outcome APPROVAL_OUTCOME_UNKNOWN_MINUTES after they
    were approved: the process stopped mid-run, or the outcome's write failed. Each is marked "unknown", with a row
    and approval_resolved, so Decisions says so and an agent may ask anew. None is run again: it may have happened,
    and an external call's held arguments are gone. The approval sweep (approval_delivery.py) runs it for each
    tenant."""
    from agenttel_server.config import settings

    before = datetime.now(timezone.utc) - timedelta(minutes=settings.approval_outcome_unknown_minutes)
    return await _mark_unknown(resolved_before=before)


async def _unknown_on_cancel(approval_id: str) -> None:
    """Mark a request whose run was cancelled "unknown", in a task of its own, so a second cancel can't cut the
    write short. One that fails leaves it to the sweep."""
    task = asyncio.ensure_future(_mark_unknown(approval_id=approval_id))
    _marking.add(task)
    task.add_done_callback(_marking.discard)
    with contextlib.suppress(Exception, asyncio.CancelledError):  # the caller raises the cancel it caught
        await asyncio.shield(task)


async def _mark_unknown(*, approval_id: str | None = None, resolved_before: datetime | None = None) -> list[ApprovalRequest]:
    """Mark ``approval_id``, or what was approved before ``resolved_before``, "unknown" where it saved no outcome,
    with a row for each, as its agent's, and word to open approval screens."""
    marked = await storage.mark_approval_outcomes_unknown(
        OUTCOME_UNKNOWN_RESULT, since=RUNS_RECORDED_SINCE, approval_id=approval_id, resolved_before=resolved_before,
    )
    for approval in marked:
        logger.warning("Approved action %s (%s) saved no outcome: marked unknown", approval.action_id, approval.action_type)
        service = approval.params.get("service")
        try:
            with rows_of_cycle(approval.cycle_id):
                await audit_logger.log_action(
                    agent_id=approval.agent_id,
                    action_type="approval_outcome_unknown",
                    description=f"Approved by {approval.resolved_by}, but its outcome is unknown: {approval.description}",
                    input_data={**approval.params, **_ask_named(approval)},
                    output_data={
                        "approval_id": approval.id, "execution_status": ExecutionOutcome.UNKNOWN.value,
                        "execution_result": OUTCOME_UNKNOWN_RESULT,
                    },
                    status="executed",
                    service=service if isinstance(service, str) and service else None,
                    outcome_detail=OUTCOME_UNKNOWN_RESULT,
                    approved_by=approval.resolved_by,
                )
        except Exception:
            logger.warning("Failed to record approval %s's outcome as unknown", approval.id, exc_info=True)
        try:
            await event_bus.publish(
                "approval_resolved",
                {
                    "approval_id": approval.id, "status": approval.status.value, "decided_by": None,
                    "action_type": approval.action_type, "execution_status": ExecutionOutcome.UNKNOWN.value,
                },
                agent_id=approval.agent_id,
            )
        except Exception:
            logger.warning("Failed to announce approval %s's outcome as unknown", approval.id, exc_info=True)
    return marked


# Why a pending freeze request closed: its figures no longer hold.
FREEZE_CLOSED_BUDGET_RECOVERED = "budget recovered"
FREEZE_CLOSED_SLO_CHANGED = "SLO changed"
# Why a request to lift a freeze closed: the Error Budget agent's own, once its budget is red again ({line}: the
# service's red line, "10%"); it, or a person's override or lift through a tool, once the freeze it was asked
# about ended, by itself, by a person, or replaced.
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


# Why a call to an external MCP server's tool, waiting on a person, closed
EXTERNAL_CALL_EXPIRED = "it waited longer than {hours:g} hours"
EXTERNAL_CALL_SERVER_REMOVED = "its server was removed"


async def close_external_calls(*, server: str | None = None) -> list[ApprovalRequest]:
    """Close the calls to an external tool still waiting on a person: those to ``server``, once it's removed, or
    with none, those waiting longer than MCP_EXTERNAL_APPROVAL_HOURS. Their held arguments go with them
    (storage), each gets its row, and open approval screens are told. Run before any request is resolved or
    listed, so a call that waited too long can't be approved late."""
    from agenttel_server.config import settings

    now = datetime.now(timezone.utc)
    if server is not None:
        reason = EXTERNAL_CALL_SERVER_REMOVED
        closed = await storage.expire_external_calls(reason, now, server=server)
    else:
        hours = settings.mcp_external_approval_hours
        reason = EXTERNAL_CALL_EXPIRED.format(hours=hours)
        closed = await storage.expire_external_calls(reason, now, asked_before=now - timedelta(hours=hours))
    await _record_closed(
        closed, reason, action_type="close_external_call", words="Closed the call to {tool} on {server}: {reason}",
    )
    return closed


async def close_lift_requests(approval_ids: Iterable[str], reason: str) -> list[ApprovalRequest]:
    """Close these requests to lift a freeze, still waiting on a person, that name the freeze they're about:
    the Error Budget agent's own ask, and a person's override or lift through a tool, which kept the freeze
    on as it was asked (ask_freeze_id), as ``close_freeze_requests`` closes freeze requests. One that kept
    none, saved before requests kept their freeze, stays."""
    closed = await storage.expire_lift_requests(list(approval_ids), reason, datetime.now(timezone.utc))
    await _record_closed(
        closed, reason, action_type="close_lift_request", words="Closed the request to lift the freeze on {service}: {reason}",
    )
    return closed


async def _record_closed(
    closed: Iterable[ApprovalRequest], reason: str, *, action_type: str, words: str, person: str | None = None,
) -> None:
    """A row for each request closed, as its agent's, and word to open approval screens. The row names
    the SLO its request named, in its params (slo_id) or kept for its ask (ask_slo_id), as the agent's
    own ask to lift a freeze keeps the freeze's, so an SLO's drill-down lists the close where it lists
    the request."""
    for approval in closed:
        service = str(approval.params.get("service", ""))
        slo_id = approval.params.get("slo_id") or approval.ask_slo_id
        try:
            await audit_logger.log_action(
                agent_id=approval.agent_id,
                action_type=action_type,
                description=words.format(
                    service=service, reason=reason,
                    server=approval.params.get("server", ""), tool=approval.params.get("tool", ""),
                ),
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
