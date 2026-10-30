"""Agent scheduler — runs agent loops on configurable intervals.

Supports both polling (default 1s) and event-driven triggers for
immediate agent execution when critical events occur.

Each tenant's settings (``agent_settings``) decide whether an agent runs
for that tenant and how often: a stopped agent or one whose policy is
``disabled`` doesn't run, and ``loop_interval_seconds`` is kept per
(agent, tenant). Settings are reloaded every tick, so a change made
through any worker applies within a second.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import TYPE_CHECKING

from agenttel_server.agents.registry import agent_registry
from agenttel_server.core.audit import audit_logger
from agenttel_server.models.agent import RECORDED_ONLY_STATUS, AgentAction, AgentStatus

if TYPE_CHECKING:
    from agenttel_server.agents.base import BaseAgent
from agenttel_server.ws.events import event_bus

logger = logging.getLogger(__name__)


class AgentScheduler:
    """Runs agent observe/reason/decide/act cycles on intervals.

    Supports event-driven triggers: call ``trigger_agent(agent_id)`` to
    wake the scheduler immediately and run that agent's cycle without
    waiting for the next poll interval.

    Each tenant's ``loop_interval_seconds`` is respected — an agent will
    not run for a tenant more often than that tenant set.  Triggered
    agents bypass the interval check, but never a stop or ``disabled``.
    """

    def __init__(self) -> None:
        self._running = False
        self._wake_event = asyncio.Event()
        self._triggered_agents: set[str] = set()
        self._last_run: dict[tuple[str, str], float] = {}  # (agent_id, tenant_id) → monotonic time

    def trigger_agent(self, agent_id: str) -> None:
        """Request immediate execution of a specific agent's cycle.

        Thread-safe and idempotent — calling multiple times before the
        scheduler wakes only runs the agent once.  Triggered agents
        bypass the loop_interval_seconds check.
        """
        self._triggered_agents.add(agent_id)
        self._wake_event.set()
        logger.info("Trigger requested for agent %s", agent_id)

    async def _get_tenant_ids(self) -> list[str]:
        """Fetch active tenant IDs, falling back to ["default"]."""
        try:
            from agenttel_server.data.storage import storage

            tenant_ids = await storage.list_active_tenant_ids()
            if tenant_ids:
                return tenant_ids
        except Exception:
            logger.debug("Failed to fetch tenant list, using default")
        return ["default"]

    async def _reload_settings(self) -> None:
        """Load every tenant's agent settings; on failure keep the last ones."""
        try:
            await agent_registry.reload_configs()
        except Exception:
            logger.warning("Could not reload agent settings; using the last loaded", exc_info=True)

    async def run(self) -> None:
        """Main scheduler loop — runs forever until stopped.

        Uses an asyncio.Event to wake early when trigger_agent() is called,
        falling back to a 1-second poll interval otherwise.

        Each agent cycle runs once per active tenant whose settings let it
        run, when that tenant's interval has elapsed (triggered agents run
        immediately), so all tenants' data is processed independently.
        """
        self._running = True
        logger.info("Agent scheduler started")

        while self._running:
            # Determine which agents to run this cycle
            triggered = set(self._triggered_agents)
            self._triggered_agents.clear()
            self._wake_event.clear()

            now = time.monotonic()

            # Fetch active tenants and their agent settings once per tick
            tenant_ids = await self._get_tenant_ids()
            await self._reload_settings()

            # Start agents that haven't started yet and restart any in ERROR.
            # Stopping an agent is a tenant setting, not the agent's status.
            for agent_info in agent_registry.list_all():
                agent = agent_registry.get(agent_info.id)
                if agent is not None and agent.status != AgentStatus.RUNNING:
                    try:
                        agent_registry.start_agent(agent.id)
                        logger.info("Started agent %s", agent.id)
                    except Exception:
                        logger.debug("Start skipped for %s", agent.id, exc_info=True)

            for agent in agent_registry.running_agents:
                is_triggered = agent.id in triggered

                # Run agent cycle for EACH active tenant that has it running
                for tenant_id in tenant_ids:
                    try:
                        from agenttel_server.platform.context import set_tenant_id

                        set_tenant_id(tenant_id)
                        if not agent.runs_for_tenant:
                            continue  # stopped, or policy disabled, for this tenant

                        # Enforce the tenant's loop interval for non-triggered runs.
                        # The first run isn't throttled: monotonic time starts at
                        # boot, so it can be shorter than the interval.
                        key = (agent.id, tenant_id)
                        last = self._last_run.get(key)
                        interval = agent.config.loop_interval_seconds
                        if not is_triggered and last is not None and (now - last) < interval:
                            continue  # Not yet time for this agent and tenant
                        self._last_run[key] = time.monotonic()

                        # An action only recorded (record-only) has its one audit row
                        # already and must not read as done: no second row, no event.
                        actions = [
                            a for a in await agent.run_cycle() if a.status != RECORDED_ONLY_STATUS
                        ]
                        await self._record_actions(agent, actions)
                        for action in actions:
                            await event_bus.publish(
                                "action_executed",
                                {
                                    "action_id": action.id,
                                    "action_type": action.action_type,
                                    "description": action.description,
                                    "status": action.status,
                                    "result": action.result,
                                    "tenant_id": tenant_id,
                                },
                                agent_id=agent.id,
                            )
                    except Exception:
                        logger.exception(
                            "Scheduler error for agent %s tenant %s",
                            agent.id,
                            tenant_id,
                        )

            # If we ran triggered agents, yield but still fall through to normal wait
            if triggered:
                await asyncio.sleep(0)  # Yield but don't skip normal cycle

            # Wait for either a trigger or the poll interval
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake_event.wait(), timeout=1.0)

    @staticmethod
    async def _record_actions(agent: BaseAgent, actions: list[AgentAction]) -> None:
        """Audit what a cycle did, once: agents that audit their own actions already have (#198)."""
        if agent.audits_own_actions:
            return
        for action in actions:
            await audit_logger.log_action(
                agent_id=agent.id,
                action_type=action.action_type,
                description=action.description,
                input_data=action.params,
                output_data={"result": action.result},
                status=action.status,
            )

    @property
    def is_running(self) -> bool:
        return self._running

    def stop(self) -> None:
        self._running = False
        self._wake_event.set()  # Wake the loop so it exits promptly
        logger.info("Agent scheduler stopped")


# Singleton
agent_scheduler = AgentScheduler()
