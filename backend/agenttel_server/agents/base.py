"""Base agent class — observe/reason/decide/act loop."""

from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import logging
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Awaitable, Iterable, Mapping
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, ClassVar

from agenttel_server.agents.breaker import CycleBreaker, parse_backoff, tell_paused, tell_recovered
from agenttel_server.models.agent import (
    RECORDED_ONLY_STATUS,
    AgentAction,
    AgentConfig,
    AgentInfo,
    AgentLogEntry,
    AgentPolicy,
    AgentStatus,
    CycleOutcome,
)
from agenttel_server.platform import self_telemetry
from agenttel_server.platform.agent_cycle import current_cycle_id, cycle_phase, cycle_scope
from agenttel_server.platform.context import in_dry_run
from agenttel_server.platform.gate_scope import (
    agent_code,
    in_the_gate,
    outside_the_gate,
    refuse_outside,
)
from agenttel_server.platform.llm.base import reset_agent_records_only, set_agent_records_only
from agenttel_server.platform.policy import RECORDED_ONLY_RESULT, records_only

if TYPE_CHECKING:
    from agenttel_server.agents.runtime import AgentRuntime
    from agenttel_server.models.approval import AskedAbout
    from agenttel_server.models.events import AgentEvent

logger = logging.getLogger(__name__)

# Agent memory written only under record-only starts with this, so it never stands for
# something that happened (see BaseAgent.cadence_key and record_only_repeats).
WOULD_HAVE_PREFIX = "would_have:"

# While a person's request runs through an agent (BaseAgent.act_for_person): that agent's
# settings as the tenant saved them, read from storage. (agent id, settings)
_saved_config_for_request: ContextVar[tuple[str, AgentConfig] | None] = ContextVar(
    "saved_config_for_request", default=None,
)


def _stamp_time(stamp: object) -> datetime | None:
    """When a cadence stamp was made: an ISO time, a datetime, or a dict with "at"."""
    if isinstance(stamp, Mapping):
        stamp = stamp.get("at")
    if isinstance(stamp, str) and stamp:
        try:
            stamp = datetime.fromisoformat(stamp)
        except ValueError:
            return None
    if not isinstance(stamp, datetime):
        return None
    return stamp if stamp.tzinfo is not None else stamp.replace(tzinfo=timezone.utc)


def _later_stamp(real: object, would_have: object) -> object:
    """The more recent of two cadence stamps (either may be missing)."""
    if not would_have:
        return real
    if not real:
        return would_have
    real_at, would_have_at = _stamp_time(real), _stamp_time(would_have)
    if real_at is None or would_have_at is None:
        return would_have if real_at is None else real
    return would_have if would_have_at >= real_at else real


def _as_agent_code(act: Any) -> Any:
    """act() as the agent's own code (platform/gate_scope.py): what it reaches, by any route, runs, asks and
    writes an action's row only through the gate."""

    @functools.wraps(act)
    async def acting(self: BaseAgent, action: AgentAction) -> AgentAction:
        with agent_code(self.id):
            return await act(self, action)

    acting.__agent_code__ = True  # type: ignore[attr-defined]
    return acting


def _only_in_the_gate(execute: Any) -> Any:
    """execute() runs an action: only where the gate opened for it (auto-approve, or an approved request's run).
    Outside, it raises outside production; in production it runs nothing and writes the one row saying so."""

    @functools.wraps(execute)
    async def executing(self: BaseAgent, action: AgentAction) -> AgentAction:
        with agent_code(self.id):
            if outside_the_gate(from_agent_only=False):
                from agenttel_server.platform.actions import refused_outside_the_gate

                refuse_outside("Running the action", self.id, action.action_type)
                return await refused_outside_the_gate(action)
            return await execute(self, action)

    executing.__agent_code__ = True  # type: ignore[attr-defined]
    return executing


class BaseAgent(ABC):
    """Abstract base class for all agents.

    Each agent implements the autonomous loop:
        observe → reason → decide → act → record → learn

    What an agent does to the world goes through the action gate (platform/actions.py), checked as it runs
    (platform/gate_scope.py): a cycle, a reactive cycle, a message, every act() and every execute() are the
    agent's own code, and in it running an action, asking a person and an action's row need the gate open.
    Every subclass's act() and execute() are wrapped so, whatever calls them.
    """

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        for name, wrap in (("act", _as_agent_code), ("execute", _only_in_the_gate)):
            method = cls.__dict__.get(name)
            if method is not None and not getattr(method, "__agent_code__", False):
                setattr(cls, name, wrap(method))

    # Position in agent lists (GET /api/agents); lower comes first.
    display_order: ClassVar[int] = 100
    # True when act()/execute() write the audit entry for every action they return
    # (executed, denied, pending, failed). The scheduler then doesn't write a second
    # one; for other agents it writes the only one. (An action only recorded under
    # record-only always gets its one row from record_only().)
    audits_own_actions: ClassVar[bool] = False
    # Under record-only: action types the real agent wouldn't decide again for the same
    # subject, because doing them changes what it sees (a proposal saved, a freeze
    # recorded, an incident opened). Recording one doesn't change that, so its "would
    # have" is written once per episode: again only after the agent stopped deciding it
    # for that subject (end_would_have), or after ``record_only_repeat_hours`` (a param,
    # 24 by default). Maps each type to the params that name its subject.
    record_only_repeats: ClassVar[dict[str, tuple[str, ...]]] = {}
    # The params each action type execute() carries out can't run without: what it acts on, and
    # what it says it does. An approved request without one, as one saved before requests carried
    # params, isn't run (platform/approval.py). A type an action gate handler runs also needs what
    # the handler declares.
    action_needs: ClassVar[dict[str, tuple[str, ...]]] = {}

    async def ask_slo(self, action_type: str, params: Mapping[str, object]) -> AskedAbout | None:
        """What a request of this agent's is about that its params don't name, read once as it's asked, in one
        read: the SLO it names and the freeze it's about (ApprovalRequest.ask_slo_id, ask_freeze_id). The row
        saying it asked names the SLO, and so do the rows answering it and its run's, so an SLO's drill-down
        lists them together; the run is handed the freeze beside its params (AgentAction.ask_freeze_id). None: what
        its params name, or none. A read that fails names none, and so does one that raises (the approval
        workflow logs it, and says read_failed), so the ask goes ahead, unless the agent read it before policy
        and refuses an ask it couldn't read, as the Error Budget agent refuses a person's override."""
        return None

    def __init__(
        self,
        agent_id: str,
        name: str,
        description: str,
        runtime: AgentRuntime | None = None,
    ) -> None:
        self.id = agent_id
        self.name = name
        self.description = description
        self.status = AgentStatus.STOPPED
        # Settings for tenants with no saved row: the global AGENT_DEFAULT_POLICY.
        from agenttel_server.config import settings
        self.default_config = AgentConfig(policy=settings.agent_default_policy)
        # Saved settings per tenant (agent_settings), reloaded by the scheduler.
        self._config_by_tenant: dict[str, AgentConfig] = {}
        self.last_run: datetime | None = None
        # Per-tenant action history with each tenant getting an independent
        # ``deque(maxlen=N)`` - O(1) append operation.
        self._recent_actions_by_tenant: dict[str, deque[AgentAction]] = {}
        # Per-tenant retention cap for ``execution_summary`` sample size.
        # For lifetime stats, query the audit log in Postgres.
        self._max_actions_per_tenant: int = 50
        # Number of actions exposed via ``/api/agents``.
        self._max_recent_actions_in_response: int = 20
        # The cycle breaker, per tenant (agents/breaker.py): after AGENT_BREAKER_FAILURES failed cycles in
        # a row the agent pauses for that tenant, for a wait that grows, and a person is told once.
        self._breaker: CycleBreaker | None = None

        # Shared patterns: the log buffer. Rate limits are the policy engine's (platform/policy.py)
        # One agent runs every tenant's cycles: a log line is its tenant's alone.
        self._log_buffer_by_tenant: dict[str, list[AgentLogEntry]] = {}
        self._max_log_buffer: int = 500

        # Observation fingerprinting — skip LLM when data unchanged.
        # Per-tenant: a fresh tenant must not match a cache entry from
        # another tenant whose observations happen to hash identically.
        self._last_fingerprint_by_tenant: dict[str, str] = {}
        self._last_analysis_by_tenant: dict[str, dict[str, object]] = {}

        # DI container — lazy-created if not provided
        if runtime is not None:
            self.runtime = runtime
        else:
            from agenttel_server.agents.runtime import create_default_runtime

            self.runtime = create_default_runtime()

    @property
    def breaker(self) -> CycleBreaker:
        """This agent's cycle breaker, made on first use from the settings."""
        breaker = getattr(self, "_breaker", None)
        if breaker is None:
            from agenttel_server.config import settings

            breaker = self._breaker = CycleBreaker(
                self.id,
                threshold=settings.agent_breaker_failures,
                backoff=parse_backoff(settings.agent_breaker_backoff_minutes),
            )
        return breaker

    def _emit_log(
        self, level: str, message: str, action_type: str | None = None, duration_ms: float | None = None,
    ) -> None:
        """Append a log entry to the buffer and log via logging."""
        entry = AgentLogEntry(
            timestamp=datetime.now(timezone.utc).isoformat(),
            level=level,
            message=message,
            action_type=action_type,
            duration_ms=duration_ms,
        )
        tenant_id = self._get_tenant_id()
        buffer = [*self._log_buffer_by_tenant.get(tenant_id, []), entry]
        self._log_buffer_by_tenant[tenant_id] = buffer[-self._max_log_buffer:]

        log_fn = getattr(logger, level if level != "warn" else "warning", logger.info)
        log_fn("Agent %s: %s", self.id, message)

    def get_logs(
        self, since: str | None = None, limit: int = 100,
    ) -> list[AgentLogEntry]:
        """Return the current tenant's log entries, optionally filtered by timestamp."""
        entries = self._log_buffer_by_tenant.get(self._get_tenant_id(), [])
        if since:
            entries = [e for e in entries if e.timestamp >= since]
        return entries[-limit:]

    def log_count(self) -> int:
        """How many log entries the current tenant has buffered."""
        return len(self._log_buffer_by_tenant.get(self._get_tenant_id(), []))

    def recent_actions_for_tenant(
        self, tenant_id: str | None = None,
    ) -> list[AgentAction]:
        """Return the per-tenant action history.

        When ``tenant_id`` is None, defaults to the current ContextVar tenant
        (set by the auth dependency on API requests, or by the scheduler on
        agent loops).  Returns a copy so callers can't mutate internal state.
        """
        from agenttel_server.platform.context import get_tenant_id

        tid = tenant_id if tenant_id is not None else get_tenant_id()
        return list(self._recent_actions_by_tenant.get(tid, []))

    def _append_action(self, action: AgentAction) -> None:
        """Record an action under its tenant_id.

        The per-tenant cap is enforced by the deque's ``maxlen`` — once the
        bucket is full, appending evicts the oldest entry automatically.
        """
        bucket = self._recent_actions_by_tenant.get(action.tenant_id)
        if bucket is None:
            bucket = deque(maxlen=self._max_actions_per_tenant)
            self._recent_actions_by_tenant[action.tenant_id] = bucket
        bucket.append(action)

    @property
    def config(self) -> AgentConfig:
        """The current tenant's settings, or the defaults if it has saved none.

        One agent object serves every tenant, so settings are kept per tenant.
        The scheduler sets the tenant before each run and the auth dependency
        sets it for each request, so both see their own tenant's settings.
        """
        from agenttel_server.platform.context import get_tenant_id

        saved = _saved_config_for_request.get()
        if saved is not None and saved[0] == self.id:
            return saved[1]
        return self._config_by_tenant.get(get_tenant_id(), self.default_config)

    @config.setter
    def config(self, value: AgentConfig) -> None:
        from agenttel_server.platform.context import get_tenant_id

        self._config_by_tenant[get_tenant_id()] = value

    def load_configs(self, by_tenant: dict[str, AgentConfig]) -> None:
        """Replace every tenant's settings with the saved ones."""
        self._config_by_tenant = dict(by_tenant)

    @property
    def runs_for_tenant(self) -> bool:
        """Whether the current tenant's settings let this agent run:
        started, and its policy isn't ``disabled``."""
        config = self.config
        return config.enabled and config.policy != AgentPolicy.DISABLED.value

    @property
    def records_only_for_tenant(self) -> bool:
        """Whether the current tenant set this agent to record-only: it keeps observing
        and reasoning, but only records the actions it would take."""
        return self.config.policy == AgentPolicy.RECORD_ONLY.value

    def cadence_key(self, key: str) -> str:
        """The memory key a decision stamps to space out repeats (e.g. one alert per window).

        Under record-only it's a key of its own: an action only recorded must not hold
        back the real one once the policy changes, nor count as having happened.
        """
        return f"{WOULD_HAVE_PREFIX}{key}" if self.records_only_for_tenant else key

    def cadence_stamp(self, key: str, stamps: Mapping[str, object] | None = None) -> object:
        """The stamp a decision reads to space out repeats of ``key`` (from the agent's
        memory, or ``stamps``).

        Under a policy that acts, only the real stamp: a "would have" never holds back
        the real action. Under record-only, the more recent of the real stamp and the
        "would have" one, so the record keeps the real cadence across the switch (a
        warning sent just before isn't recorded again as one it would have raised).
        """
        store = stamps if stamps is not None else self.memory  # type: ignore[attr-defined]
        real = store.get(key)
        if not self.records_only_for_tenant:
            return real
        return _later_stamp(real, store.get(f"{WOULD_HAVE_PREFIX}{key}"))

    async def stamp_decided(self, action: AgentAction, key: str, value: object = None) -> None:
        """Stamp a decided action's cadence (``key`` from cadence_key): the time, or ``value``.
        The action keeps the key: one that failed, or a "would have" whose row can't be written,
        gives it back (take_back_stamps), so that the stamp doesn't hold back what never happened."""
        action.stamps.append(key)  # first: one whose save fails is in this process all the same, to be given back
        await self.memory.set(key, value if value is not None else datetime.now(timezone.utc).isoformat())  # type: ignore[attr-defined]

    async def take_back_stamps(self, action: AgentAction) -> None:
        """The stamps of a decided action that failed or has no row (see stamp_decided). One whose save
        fails is given back in this process, and stops none of the others."""
        for key in action.stamps:
            try:
                await self.memory.set(key, None)  # type: ignore[attr-defined]
            except Exception as exc:
                logger.warning("Agent %s couldn't save that '%s' gave a stamp back: %s", self.id, action.action_type, type(exc).__name__)

    async def act_for_person(self, action: AgentAction) -> AgentAction:
        """Hand a person's request to the agent (e.g. asking to override a freeze).

        It's decided with the agent's settings as the tenant saved them, read from
        storage as the action gate reads them, not with this process's copy (an api
        process doesn't reload saved settings, so its copy can be stale).
        """
        from agenttel_server.platform.policy import saved_agent_config

        saved = await saved_agent_config(self.id)
        token = _saved_config_for_request.set((self.id, saved or self.default_config))
        try:
            return await self.act(action)
        finally:
            _saved_config_for_request.reset(token)

    async def _publish_done(self, event: AgentEvent) -> None:
        """Announce an action that's done and audited: an event that can't go out doesn't
        change how the action ended (its one audit row already says)."""
        from agenttel_server.agents.coordinator import coordinator

        try:
            await coordinator.publish_event(event)
        except Exception:
            logger.warning("Agent %s: failed to publish %s", self.id, event.event_type, exc_info=True)

    def not_done_description(self, action: AgentAction) -> str:
        """The words of the row of a decided action that didn't happen: only recorded (record_only), or
        refused by policy where an agent's act() writes that row with them. The words it was decided
        with, unless the agent gives others, as for words that ask a question nobody was asked."""
        return action.description

    async def record_only(self, action: AgentAction, *, asked: AskedAbout | None = None) -> AgentAction:
        """Record an action the agent would have taken, without taking it (record-only).

        Exactly one audit row, outcome ``skipped``, with the action's params (the same
        service and operation a real run records), and the SLO its ask would name
        (unasked_names; ``asked``, the read an agent made before policy). Nothing runs, nobody
        is asked, no notification or action event goes out, and no state says it happened.
        """
        from agenttel_server.platform.audit import audit_logger

        action.status = RECORDED_ONLY_STATUS
        action.result = RECORDED_ONLY_RESULT
        await audit_logger.log_action(
            agent_id=self.id,
            action_type=action.action_type,
            description=self.not_done_description(action),
            input_data={**action.params, **await self.unasked_names(action, asked)},
            output_data={"action_id": action.id, "result": action.result},
            status=RECORDED_ONLY_STATUS,
        )
        return action

    async def unasked_names(self, action: AgentAction, asked: AskedAbout | None = None) -> dict[str, object]:
        """What the row of an action that asks nobody names that its params don't: one only recorded
        (record_only), or refused by policy where an agent's act() writes that row. The SLO its ask would
        name (ask_slo), read as the row is written, through the read a request's ask goes through
        (platform/approval.py, read_ask), so the two can't drift and an SLO's drill-down lists the row where
        the request's rows would be: {"slo_id": ...}, or {} for none, as for one whose hook fails.
        ``asked``: that read, made already before policy (as the Error Budget agent reads a person's
        override), which the row names rather than reading it again."""
        from agenttel_server.platform.approval import read_ask

        if asked is None:
            asked = await read_ask(self.ask_slo, self.id, action.action_type, action.params)
        return {"slo_id": asked.slo_id} if asked.slo_id else {}

    def _repeat_key(self, action_type: str, params: Mapping[str, object]) -> str | None:
        """The memory key that spaces out a "would have" of ``action_type`` for the subject
        its params name (record_only_repeats); None for a type that isn't spaced out."""
        subject_params = self.record_only_repeats.get(action_type)
        if subject_params is None or getattr(self, "memory", None) is None:
            return None
        subject = "|".join(str(params.get(p, "")) for p in subject_params)
        return f"{WOULD_HAVE_PREFIX}{action_type}:{subject}"

    async def end_would_have(self, action_type: str, params: Mapping[str, object]) -> None:
        """The agent no longer decides ``action_type`` for this subject (the service
        recovered, the operation got an SLO): its next "would have" is a new episode,
        recorded again whenever it comes (record_only_repeats)."""
        key = self._repeat_key(action_type, params)
        if key is not None and self.memory.get(key) is not None:  # type: ignore[attr-defined]
            await self.memory.set(key, None)  # type: ignore[attr-defined]

    async def end_would_haves_except(
        self, action_type: str, deciding: Iterable[Mapping[str, object]],
    ) -> None:
        """``end_would_have`` for every subject of ``action_type`` but those the agent
        still decides it for (``deciding``: their params)."""
        if action_type not in self.record_only_repeats or getattr(self, "memory", None) is None:
            return
        keep = {self._repeat_key(action_type, params) for params in deciding}
        for key in self.memory.keys_with_prefix(f"{WOULD_HAVE_PREFIX}{action_type}:"):  # type: ignore[attr-defined]
            if key not in keep and self.memory.get(key) is not None:  # type: ignore[attr-defined]
                await self.memory.set(key, None)  # type: ignore[attr-defined]

    def _recorded_recently(self, key: str, now: datetime) -> bool:
        last = self.memory.get(key)  # type: ignore[attr-defined]
        if not last:
            return False
        try:
            hours = float(self.config.params.get("record_only_repeat_hours", 24))
            return now - datetime.fromisoformat(str(last)) < timedelta(hours=hours)
        except (TypeError, ValueError):
            return False

    async def _record_only_in_cycle(self, action: AgentAction) -> bool:
        """Record a decided action the agent's policy only records; False when the same
        "would have" was recorded in this episode (see record_only_repeats)."""
        with in_the_gate(self.id):
            now = datetime.now(timezone.utc)
            key = self._repeat_key(action.action_type, action.params)
            if key is not None and self._recorded_recently(key, now):
                return False
            await self.record_only(action)
            if key is not None:
                await self.memory.set(key, now.isoformat())  # type: ignore[attr-defined]
            return True

    @property
    def info(self) -> AgentInfo:
        actions = self.recent_actions_for_tenant()
        sample_size = len(actions)
        today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        actions_today = sum(1 for a in actions if a.created_at >= today_start)
        # Execution-success counts actions whose act() returned without raising
        # ("executed") and those queued for approval ("approved"). This is a
        # LIVENESS signal — a sudden drop indicates the agent code is broken,
        # NOT that decisions got worse.
        successful = sum(1 for a in actions if a.status in ("executed", "approved"))
        execution_summary = {
            "overall": round(successful / sample_size * 100, 1) if sample_size > 0 else None,
            "sample_size_sufficient": sample_size >= 10,
        }
        return AgentInfo(
            id=self.id,
            name=self.name,
            description=self.description,
            # Stopped or disabled for this tenant shows as stopped, even while
            # the agent runs for other tenants.
            status=self._tenant_status(),
            config=self.config,
            last_run=self.last_run,
            last_heartbeat=self.last_run,
            actions_today=actions_today,
            execution_summary=execution_summary,
            recent_actions=actions[-self._max_recent_actions_in_response:],
        )

    def _tenant_status(self) -> AgentStatus:
        """The status the current tenant sees: paused by its breaker for it (or due its one cycle to try again)
        shows as error, here or, read first, in the process running its cycles, so an api process that runs no
        agent (AGENTTEL_ROLE) shows it too; stopped or disabled for it shows as stopped, even while the agent
        runs for other tenants."""
        if self.runs_for_tenant and self.breaker.is_tripped(self._get_tenant_id()):
            return AgentStatus.ERROR
        if self.status == AgentStatus.RUNNING and not self.runs_for_tenant:
            return AgentStatus.STOPPED
        return self.status

    @property
    def consecutive_failures(self) -> int:
        """The current tenant's failed cycles in a row."""
        return self.breaker.health(self._get_tenant_id()).consecutive_failures

    def _get_tenant_id(self) -> str:
        """Return the tenant_id this agent should operate under: the one in context, always.

        The scheduler sets the ContextVar before calling run_cycle() so that
        agents process each active tenant in turn. Nothing in a tenant's settings
        can name another tenant.
        """
        from agenttel_server.platform.context import get_tenant_id

        return get_tenant_id()

    async def run_cycle(self) -> list[AgentAction]:
        """Execute one observe → reason → decide → act cycle.

        Sets tenant context before running so that all storage calls
        within the cycle are scoped to the correct tenant.

        A failed cycle is logged and the next tick tries again, until the tenant's breaker opens
        (agents/breaker.py): then nothing runs for it until its wait is over.
        """
        with agent_code(self.id):
            if self.status != AgentStatus.RUNNING:
                return []

            # Ensure tenant context is set for background agent loops
            from agenttel_server.platform.context import set_tenant_id

            tenant_id = self._get_tenant_id()
            set_tenant_id(tenant_id)
            if self.breaker.tick(tenant_id, timedelta(seconds=self.config.loop_interval_seconds)):
                # Paused: the shared key is written again with this tick's cycle interval once it's past half its
                # life, so a tenant that lengthened it is still read as paused until its next cycle can run
                await self.breaker.refresh_paused(tenant_id)
                return []

            # Read this tenant's memory if this process hasn't yet (e.g. a new tenant).
            memory = getattr(self, "memory", None)
            if memory is not None and hasattr(memory, "ensure_loaded"):
                await memory.ensure_loaded()

            # Set current agent for LLM usage attribution
            try:
                from agenttel_server.platform.llm.usage_tracker import set_current_agent
                set_current_agent(self.id)
            except Exception:
                pass

            import time as _time
            cycle_start = _time.monotonic()
            # Under record-only nothing it decides runs: no background LLM call (get_provider_for_scope).
            records_only_token = set_agent_records_only(self.records_only_for_tenant)

            with cycle_scope(self.id, tenant_id) as cycle, self_telemetry.workflow_span(
                self.id, cycle_id=cycle.id, tenant_id=tenant_id, description=self.description,
            ) as span:
                failed = True  # until it's through: a cancelled cycle didn't work either
                try:
                    self._emit_log("info", "Cycle started: observing", action_type="observe")
                    with cycle_phase("observe", self.id):
                        observations = await self.observe()
                    if not observations:
                        # Advance last_run on the idle-cycle path so an agent that ticks
                        # but sees no work doesn't look identical to a broken/uncalled one.
                        # Exception paths still leave last_run stale (the "agent broken"
                        # signal).
                        self.last_run = datetime.now(timezone.utc)
                        await self._cycle_worked(tenant_id)
                        self._emit_log("info", "No observations, cycle complete", action_type="complete")
                        failed = False
                        return []

                    obs_count = len(observations) if isinstance(observations, dict) else 0
                    self._emit_log("info", f"Observed {obs_count} data points", action_type="observe")

                    # Observation fingerprinting: skip LLM if data is unchanged.
                    # Cache is per-tenant — see _last_fingerprint_by_tenant.
                    fingerprint = hashlib.sha256(
                        json.dumps(observations, default=str, sort_keys=True).encode()
                    ).hexdigest()
                    tid = self._get_tenant_id()
                    cached_fingerprint = self._last_fingerprint_by_tenant.get(tid)
                    cached_analysis = self._last_analysis_by_tenant.get(tid)

                    if fingerprint == cached_fingerprint and cached_analysis:
                        logger.debug(
                            "Agent %s tenant %s: observations unchanged, reusing cached analysis",
                            self.id, tid,
                        )
                        analysis = cached_analysis
                        span.set(self_telemetry.CYCLE_REUSED_ANALYSIS, True)
                        self._emit_log("info", "Reusing cached analysis (fingerprint match)", action_type="reason")
                    else:
                        self._emit_log("info", "Reasoning over observations", action_type="reason")
                        with cycle_phase("reason", self.id):
                            analysis = await self.reason(observations)
                        self._last_fingerprint_by_tenant[tid] = fingerprint
                        self._last_analysis_by_tenant[tid] = analysis
                        self._emit_log("info", "Analysis complete", action_type="reason")

                    self._emit_log("info", "Deciding on actions", action_type="decide")
                    with cycle_phase("decide", self.id):
                        actions = await self.decide(analysis)
                    self._emit_log("info", f"Decided on {len(actions)} action(s)", action_type="decide")

                    with cycle_phase("act", self.id) as acting:
                        executed = await self.act_on_decided(actions)
                        acting.set(self_telemetry.ACTIONS_DECIDED, len(actions))
                    with cycle_phase("learn", self.id):
                        await self.learn(executed)

                    # Only a whole cycle, learn() too, is one that worked
                    self.last_run = datetime.now(timezone.utc)
                    await self._cycle_worked(tenant_id)

                    duration_ms = (_time.monotonic() - cycle_start) * 1000
                    self._emit_log(
                        "info",
                        f"Cycle complete: {len(executed)} action(s) in {duration_ms:.0f}ms",
                        action_type="complete",
                        duration_ms=duration_ms,
                    )
                    failed = False
                    return executed

                except Exception as exc:
                    span.failed(exc)
                    trip = self.breaker.failed(tenant_id)
                    failures = self.breaker.health(tenant_id).consecutive_failures
                    logger.warning("Agent %s cycle failed (attempt %d)", self.id, failures, exc_info=True)
                    self._emit_log("error", f"Cycle failed (attempt {failures})")
                    if trip is not None:
                        self._emit_log(
                            "error", f"Paused after {failures} failed cycles in a row, until {trip.paused_until.isoformat()}",
                        )
                        if trip.tell:
                            await tell_paused(self.name, self.id, trip, self.breaker.health(tenant_id))
                        await self.breaker.share(tenant_id)
                    return []
                finally:
                    reset_agent_records_only(records_only_token)
                    seconds = _time.monotonic() - cycle_start
                    self._cycle_ended(cycle.outcome(failed=failed), seconds, span)
                    self._over_interval(tenant_id, seconds)

    def _over_interval(self, tenant_id: str, seconds: float) -> None:
        """A scheduled cycle longer than its interval, failed or not (its time was spent): counted, and one warning
        that names the agent, the tenant, its duration and its interval. The scheduler's next cycles wait for it."""
        interval = self.config.loop_interval_seconds
        if seconds <= interval:
            return
        from agenttel_server.platform import prometheus

        prometheus.AGENT_CYCLES_OVER_INTERVAL.labels(self.id).inc()
        logger.warning(
            "Agent %s cycle for tenant %s took %.1f s, longer than its %d s interval",
            self.id, tenant_id, seconds, interval,
        )

    def _cycle_ended(self, outcome: CycleOutcome, seconds: float, span: object) -> None:
        """A cycle's outcome, where it's read: its span, Prometheus, and the agent's log when it isn't ok."""
        from agenttel_server.platform import prometheus

        span.set(self_telemetry.CYCLE_OUTCOME, outcome.value)  # type: ignore[attr-defined]
        prometheus.AGENT_CYCLES.labels(self.id, outcome.value).inc()
        prometheus.AGENT_CYCLE_SECONDS.labels(self.id).observe(seconds)
        if outcome not in (CycleOutcome.OK, CycleOutcome.ERROR):  # an error has its own lines
            self._emit_log("warn" if outcome != CycleOutcome.REFUSED else "info", f"Cycle outcome: {outcome.value}")

    async def _cycle_worked(self, tenant_id: str) -> None:
        """A cycle worked: the tenant's breaker closes, also where the API reads it (one an earlier process left
        too), and a person told it was paused hears it works again."""
        recovered = self.breaker.succeeded(tenant_id)
        await self.breaker.share(tenant_id)
        if recovered:
            self._emit_log("info", "Working again after a pause", action_type="complete")
            await tell_recovered(self.name, self.id)

    async def act_on_decided(self, actions: list[AgentAction]) -> list[AgentAction]:
        """Do with what decide() returned what a cycle does: dry run, record-only, act() (whose gate applies
        the policy and its rate limits). Returns what happened: an action only recorded isn't in it."""
        executed: list[AgentAction] = []
        cycle_id = current_cycle_id()
        for action in actions:
            if action.cycle_id is None:  # its rows say which cycle decided it, also those written after it ends
                action.cycle_id = cycle_id
            recording_only = records_only(action.action_type, self.config.policy, self.id)

            # Dry-run mode
            if in_dry_run():
                action.status = "dry_run"
                self._emit_log("info", f"Dry-run: {action.action_type} — {action.description}", action_type="act")
                executed.append(action)
                continue

            # Record-only: written down, never run or asked about. Not returned (no
            # action event, no second audit row) and not learnt from: nothing happened.
            if recording_only:
                await self._record_decided(action)
                continue

            try:
                result = await self.act(action)
            except Exception:
                logger.warning(
                    "Agent %s action '%s' failed, skipping",
                    self.id, action.action_type, exc_info=True,
                )
                self._emit_log("warn", f"Action {action.action_type} failed", action_type="act")
                if action.status != "pending_approval":  # past that, its request is saved: another would be a second
                    with contextlib.suppress(Exception):
                        await self.take_back_stamps(action)
                continue

            try:
                if result.status == RECORDED_ONLY_STATUS:  # act() recorded it only: nothing happened
                    await self.action_handled(result)
                    continue
                if result.finishes:  # the earlier one was returned, announced and learnt from
                    await self.action_handled(result)
                    continue
                self._append_action(result)
                executed.append(result)
                self._emit_log("info", f"Executed: {action.action_type}", action_type="act")
                if result.status == "failed":  # nothing happened, so it's decided again next cycle
                    with contextlib.suppress(Exception):
                        await self.take_back_stamps(action)
                    continue
                await self.action_handled(result)
            except Exception:
                logger.warning(
                    "Agent %s action '%s' failed, skipping",
                    self.id, action.action_type, exc_info=True,
                )
                self._emit_log("warn", f"Action {action.action_type} failed", action_type="act")
        return executed

    async def _record_decided(self, action: AgentAction) -> None:
        """Record one decided action, on its own: a row that can't be written loses neither the
        rest of the cycle's nor, with no stamp left to hold it back, itself."""
        try:
            recorded = await self._record_only_in_cycle(action)
        except Exception:
            logger.warning("Agent %s couldn't record '%s'", self.id, action.action_type, exc_info=True)
            self._emit_log("warn", f"Couldn't record {action.action_type}", action_type="act")
            with contextlib.suppress(Exception):
                await self.take_back_stamps(action)
            return
        if recorded:
            self._emit_log(
                "info", f"Recorded only: {action.action_type} — {action.description}", action_type="act",
            )
        try:
            await self.action_handled(action)
        except Exception:
            logger.warning("Agent %s: '%s' has its row, but no stamp", self.id, action.action_type, exc_info=True)

    async def action_handled(self, action: AgentAction) -> None:
        """A decided action has its row: it ran, it's waiting for approval, or it's only
        recorded. Not called in a dry run, when it failed, or when something stopped it before its row.

        Where a stamp goes when a lost row couldn't be made up for: one stamped earlier, in
        observe() or decide(), is gone with the row if the cycle stops in between, and a dry run
        would use it up. Override it for such a stamp.
        """

    async def run_reactive_cycle(self) -> list[AgentAction]:
        """A cycle an event set off, outside the schedule: observe, reason, decide and act,
        with every action treated as the scheduled cycle treats it.

        decide() stamps what it decided (a warning sent, a count reset), so throwing its
        actions away would hold back the next real one, and lose its record under
        record-only. An agent that isn't running for this tenant doesn't react.
        """
        with agent_code(self.id):
            if self.status != AgentStatus.RUNNING or not self.runs_for_tenant or self.breaker.is_paused(self._get_tenant_id()):
                return []
            memory = getattr(self, "memory", None)
            if memory is not None and hasattr(memory, "ensure_loaded"):
                await memory.ensure_loaded()

            # Its LLM calls are its own, as in a scheduled cycle: counted against its token budget, and none
            # under record-only. An event can arrive from inside another agent's cycle, with that agent's.
            import time as _time

            from agenttel_server.platform.llm.usage_tracker import (
                get_current_agent,
                set_current_agent,
            )

            calling = get_current_agent()
            set_current_agent(self.id)
            records_only_token = set_agent_records_only(self.records_only_for_tenant)
            started = _time.monotonic()
            tenant_id = self._get_tenant_id()
            with cycle_scope(self.id, tenant_id, reactive=True) as cycle, self_telemetry.workflow_span(
                self.id, cycle_id=cycle.id, tenant_id=tenant_id, description=self.description, reactive=True,
            ) as span:
                failed = True  # until it's through: an exception leaves the span with its type
                try:
                    with cycle_phase("observe", self.id):
                        observations = await self.observe()
                    if not observations:
                        failed = False
                        return []
                    with cycle_phase("reason", self.id):
                        analysis = await self.reason(observations)
                    if not analysis:
                        failed = False
                        return []
                    with cycle_phase("decide", self.id):
                        decided = await self.decide(analysis)
                    with cycle_phase("act", self.id):
                        executed = await self.act_on_decided(decided)
                    with cycle_phase("learn", self.id):
                        await self.learn(executed)
                    failed = False
                finally:
                    reset_agent_records_only(records_only_token)
                    set_current_agent(calling)
                    self._cycle_ended(cycle.outcome(failed=failed), _time.monotonic() - started, span)
                await self.audit_actions(executed)
            await self.announce_actions(executed)
            return executed

    async def audit_actions(self, actions: list[AgentAction]) -> None:
        """A cycle's actions' audit rows, once: agents that audit their own already have."""
        with in_the_gate(self.id):
            if self.audits_own_actions:
                return
            from agenttel_server.platform.audit import audit_logger

            for action in actions:
                await audit_logger.log_action(
                    agent_id=self.id,
                    action_type=action.action_type,
                    description=action.description,
                    input_data=action.params,
                    output_data={"result": action.result},
                    status=action.status,
                    cycle_id=action.cycle_id,
                )

    async def announce_actions(self, actions: list[AgentAction], tenant_id: str | None = None) -> None:
        """The action event of each of a cycle's actions."""
        from agenttel_server.platform.context import get_tenant_id
        from agenttel_server.ws.events import event_bus

        for action in actions:
            await event_bus.publish(
                "action_executed",
                {
                    "action_id": action.id,
                    "action_type": action.action_type,
                    "description": action.description,
                    "status": action.status,
                    "result": action.result,
                    "tenant_id": tenant_id or get_tenant_id(),
                },
                agent_id=self.id,
            )

    @abstractmethod
    async def observe(self) -> dict[str, object]:
        """Observe current state from telemetry data.

        Returns a dict of observations that will be passed to reason().
        """

    @abstractmethod
    async def reason(self, observations: dict[str, object]) -> dict[str, object]:
        """Analyze observations against baselines, policies, and history.

        Returns analysis that will be passed to decide().
        """

    @abstractmethod
    async def decide(self, analysis: dict[str, object]) -> list[AgentAction]:
        """Determine what actions to take (if any).

        Returns a list of proposed actions.
        """

    @abstractmethod
    async def act(self, action: AgentAction) -> AgentAction:
        """Execute an action (or queue it for approval).

        Returns the action with updated status and result.
        """

    async def execute(self, action: AgentAction) -> AgentAction:
        """Carry out an action that policy or a person approved.

        Agents override this for their own action types. The default runs a
        handler registered with the action gate, if the type has one.
        """
        from agenttel_server.platform.actions import has_action_handler, run_action

        if has_action_handler(action.action_type):
            return await run_action(action)
        action.status = "failed"
        action.result = f"{self.name} can't carry out {action.action_type} after approval yet"
        if self.audits_own_actions:
            from agenttel_server.platform.audit import audit_logger

            await audit_logger.log_action(
                agent_id=self.id, action_type=action.action_type, description=action.description,
                input_data=action.params, output_data={"result": action.result}, status="failed",
            )
        return action

    async def learn(self, actions: list[AgentAction]) -> None:
        """Update memory with outcomes for future decisions.

        Override in subclasses to implement learning.
        """

    def _needs_llm_reasoning(self, heuristic_result: dict[str, object], observations: dict[str, object]) -> bool:
        """Determine if LLM reasoning is needed beyond heuristics.

        Override in subclasses for agent-specific LLM gates. Default
        implementation always returns True (LLM always called).
        """
        return True

    def _compute_observation_delta(
        self, previous: dict[str, object], current: dict[str, object]
    ) -> dict[str, object]:
        """Compute changed fields between two observation dicts.

        Returns only the keys that changed plus a list of unchanged keys.
        Useful for sending incremental context to the LLM.
        """
        delta: dict[str, object] = {}
        for key in current:
            if key not in previous or previous[key] != current[key]:
                delta[key] = current[key]
        if delta:
            unchanged = [k for k in current if k not in delta]
            if unchanged:
                delta["_unchanged_keys"] = unchanged
        return delta if delta else current

    async def insights(self) -> dict | None:
        """This agent's detail-page data (GET /api/agents/{id}/insights).

        Return None to use the platform's built-in view for this agent.
        """
        return None

    def service_findings(
        self, service: str | None,
    ) -> list[dict] | None | Awaitable[list[dict] | None]:
        """This agent's findings for GET /api/agents/insights, optionally for one service.

        Each item: {"agent", "type", "severity", "service", "summary", "data"}.
        Return None to use the platform's built-in view for this agent.

        May be ``async def``, so it can read storage. For this version, the platform awaits
        the result only when it is awaitable, so a plain ``def`` keeps working.
        """
        return None

    def register_capabilities(self) -> list:
        """Return tools this agent exposes. Override in subclasses.

        Called by start() to register tools with CapabilityRegistry.
        Default returns empty list — agents without tools still work.
        """
        return []

    async def _dispatch_message(self, message) -> dict[str, object]:
        """Route coordinator messages to registered tool handlers, with fallback.

        Flow:
        1. Check if message.query matches a registered tool name for this agent
        2. If match: call tool handler via CapabilityRegistry (validated, typed)
        3. If no match: fall back to self.handle_message(message) if it exists
        4. If no handle_message: return error dict
        """
        with agent_code(self.id):
            from agenttel_server.agents.capabilities import capability_registry
            from agenttel_server.models.capabilities import ToolCallContext

            query = message.query if hasattr(message, "query") else ""
            params = message.params if hasattr(message, "params") else {}

            # Check if query matches a registered tool name
            tool_index_key = (self.id, query)
            if tool_index_key in capability_registry._tool_index:
                # Route through registry for validation + timeout
                context = ToolCallContext(
                    tenant_id=self._get_tenant_id(),
                    caller_agent_id=getattr(message, "from_agent", "unknown"),
                )
                result = await capability_registry.call_tool(
                    self.id, query, params, context,
                )
                if result.success:
                    if hasattr(result.data, "model_dump"):
                        return result.data.model_dump()
                    return result.data if isinstance(result.data, dict) else {"data": result.data}
                return {"error": result.error.message if result.error else "Unknown error"}

            # Fallback to existing handle_message
            if hasattr(self, "handle_message"):
                handler = self.handle_message
                if callable(handler):
                    import asyncio
                    if asyncio.iscoroutinefunction(handler):
                        return await handler(message)
                    return handler(message)

            # No handler found
            return {"error": f"Unknown query '{query}' for agent {self.id}"}

    async def call_tool(
        self,
        agent_id: str,
        tool_name: str,
        params: dict[str, object] | None = None,
    ):
        """Call another agent's tool via the shared CapabilityRegistry.

        Auto-fills tenant context from self. Any agent can call any other agent.
        Returns ToolCallResult (never raises).
        """
        from agenttel_server.agents.capabilities import capability_registry
        from agenttel_server.models.capabilities import ToolCallContext

        context = ToolCallContext(
            tenant_id=self._get_tenant_id(),
            caller_agent_id=self.id,
        )
        return await capability_registry.call_tool(
            agent_id, tool_name, params or {}, context,
        )

    def discover_tools(self, need: str, agent_id: str | None = None) -> list:
        """Find tools across all agents matching a need description.

        Delegates to CapabilityRegistry.find_tools(). Returns list of AgentTool.
        """
        from agenttel_server.agents.capabilities import capability_registry

        return capability_registry.find_tools(need=need, agent_id=agent_id, tenant_id=self._get_tenant_id())

    def start(self) -> None:
        self.status = AgentStatus.RUNNING
        _ = self.breaker  # its health numbers have a series from the start

        # Register tools and route coordinator messages through them
        from agenttel_server.config import settings
        if settings.agent_tools_enabled:
            try:
                tools = self.register_capabilities()
                if tools:
                    from agenttel_server.agents.capabilities import capability_registry
                    capability_registry.register_tools(self.id, tools)
                    logger.info("Agent %s registered %d tool(s)", self.id, len(tools))

                # Replace coordinator handler with _dispatch_message
                # (routes to tools first, falls back to handle_message)
                from agenttel_server.agents.coordinator import coordinator
                coordinator.register_handler(self.id, self._dispatch_message)
            except Exception as exc:
                from agenttel_server.agents.capabilities import ToolNameClashError

                if isinstance(exc, ToolNameClashError):
                    # Two tools with one MCP name: a client couldn't tell them apart, so the server doesn't start
                    raise
                logger.warning(
                    "Agent %s: tool registration failed, continuing without tools",
                    self.id, exc_info=True,
                )

        logger.info("Agent %s started", self.id)

    def stop(self) -> None:
        # Unregister tools
        from agenttel_server.config import settings
        if settings.agent_tools_enabled:
            try:
                from agenttel_server.agents.capabilities import capability_registry
                capability_registry.unregister_tools(self.id)
            except Exception:
                logger.warning("Agent %s: tool unregistration failed", self.id, exc_info=True)

        self.status = AgentStatus.STOPPED
        logger.info("Agent %s stopped", self.id)


BaseAgent.execute = _only_in_the_gate(BaseAgent.execute)  # type: ignore[method-assign]
