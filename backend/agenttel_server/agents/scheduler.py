"""Agent scheduler — runs agent loops on configurable intervals.

Supports both polling (default 1s) and event-driven triggers for
immediate agent execution when critical events occur.  Respects each
agent's ``config.loop_interval_seconds`` so agents don't run more
often than configured.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time

from agenttel_server.agents.registry import agent_registry
from agenttel_server.core.audit import audit_logger
from agenttel_server.ws.events import event_bus

logger = logging.getLogger(__name__)


class AgentScheduler:
    """Runs agent observe/reason/decide/act cycles on intervals.

    Supports event-driven triggers: call ``trigger_agent(agent_id)`` to
    wake the scheduler immediately and run that agent's cycle without
    waiting for the next poll interval.

    Each agent's ``config.loop_interval_seconds`` is respected — an
    agent will not be polled more frequently than its configured
    interval.  Triggered agents always bypass the interval check.
    """

    def __init__(self) -> None:
        self._running = False
        self._wake_event = asyncio.Event()
        self._triggered_agents: set[str] = set()
        self._last_run: dict[str, float] = {}  # agent_id → monotonic time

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

    async def run(self) -> None:
        """Main scheduler loop — runs forever until stopped.

        Uses an asyncio.Event to wake early when trigger_agent() is called,
        falling back to a 1-second poll interval otherwise.  Only runs each
        agent when its configured loop_interval_seconds has elapsed since its
        last run (triggered agents always run immediately).

        Each agent cycle is run once per active tenant so that all tenants'
        data is processed independently with proper isolation.
        """
        self._running = True
        logger.info("Agent scheduler started")

        while self._running:
            # Determine which agents to run this cycle
            triggered = set(self._triggered_agents)
            self._triggered_agents.clear()
            self._wake_event.clear()

            now = time.monotonic()

            # Fetch active tenants once per scheduler tick
            tenant_ids = await self._get_tenant_ids()

            # Auto-start all registered agents that aren't running yet
            for agent_info in agent_registry.list_all():
                if agent_info.status != "running":
                    try:
                        agent_registry.start_agent(agent_info.id)
                        logger.info("Auto-started agent %s", agent_info.id)
                    except Exception:
                        logger.debug("Auto-start skipped for %s", agent_info.id, exc_info=True)

            for agent in agent_registry.running_agents:
                try:
                    is_triggered = agent.id in triggered

                    # Enforce per-agent loop interval for non-triggered runs
                    if not is_triggered:
                        last = self._last_run.get(agent.id, 0.0)
                        interval = getattr(agent.config, "loop_interval_seconds", 30)
                        if (now - last) < interval:
                            continue  # Not yet time for this agent

                    # If we have a triggered set but this agent isn't in it,
                    # only run it if its interval has elapsed (handled above)
                    if triggered and not is_triggered:
                        # Already passed interval check above, so run it
                        pass

                    self._last_run[agent.id] = time.monotonic()

                    # Run agent cycle for EACH active tenant
                    for tenant_id in tenant_ids:
                        try:
                            from agenttel_server.platform.context import set_tenant_id

                            set_tenant_id(tenant_id)
                            actions = await agent.run_cycle()
                            for action in actions:
                                await audit_logger.log_action(
                                    agent_id=agent.id,
                                    action_type=action.action_type,
                                    description=action.description,
                                    input_data=action.params,
                                    output_data={"result": action.result},
                                    status=action.status,
                                )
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
                except Exception:
                    logger.exception("Scheduler error for agent %s", agent.id)

            # If we ran triggered agents, yield but still fall through to normal wait
            if triggered:
                await asyncio.sleep(0)  # Yield but don't skip normal cycle

            # Wait for either a trigger or the poll interval
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake_event.wait(), timeout=1.0)

    @property
    def is_running(self) -> bool:
        return self._running

    def stop(self) -> None:
        self._running = False
        self._wake_event.set()  # Wake the loop so it exits promptly
        logger.info("Agent scheduler stopped")


# Singleton
agent_scheduler = AgentScheduler()
