"""Custom agent registry — manages lifecycle of user-defined custom agents.

Provides CRUD operations for custom agent configurations and integrates
with the main AgentRegistry so that custom agents appear alongside
built-in agents in the platform.
"""

from __future__ import annotations

import json
import logging
from copy import deepcopy
from pathlib import Path

from agenttel_server.agents.custom.agent import CustomAgent
from agenttel_server.agents.registry import agent_registry
from agenttel_server.models.agent import AgentInfo, AgentStatus

logger = logging.getLogger(__name__)

# Persistent storage directory for custom agent configs (JSON files)
_CONFIG_DIR = Path("data/custom_agents")


# ---------------------------------------------------------------------------
# Example configuration for documentation / testing
# ---------------------------------------------------------------------------

EXAMPLE_CONFIG: dict[str, object] = {
    "agent_id": "payment-health",
    "name": "Payment Health Agent",
    "description": (
        "Monitors payment and checkout services for latency spikes, elevated "
        "error rates, and throughput drops.  Raises alerts, and alerts the "
        "on-call team when critical thresholds are breached."
    ),
    "target_services": [
        "payment-*",
        "checkout-*",
        "billing-service",
    ],
    "rules": [
        {
            "name": "High error rate",
            "metric": "error_rate",
            "condition": "gt",
            "threshold": 0.05,
            "severity": "critical",
            "action_type": "alert_oncall",
            "cooldown_minutes": 10,
        },
        {
            "name": "Elevated error rate",
            "metric": "error_rate",
            "condition": "gt",
            "threshold": 0.02,
            "severity": "high",
            "action_type": "custom_alert",
            "cooldown_minutes": 15,
        },
        {
            "name": "Latency P99 spike",
            "metric": "latency_p99",
            "condition": "gt",
            "threshold": 500.0,
            "severity": "high",
            "action_type": "alert_oncall",
            "cooldown_minutes": 10,
        },
        {
            "name": "Latency P50 degradation",
            "metric": "latency_p50",
            "condition": "gt",
            "threshold": 200.0,
            "severity": "medium",
            "action_type": "custom_alert",
            "cooldown_minutes": 20,
        },
        {
            "name": "Throughput drop",
            "metric": "throughput",
            "condition": "lt",
            "threshold": 10.0,
            "severity": "medium",
            "action_type": "custom_alert",
            "cooldown_minutes": 15,
        },
        {
            "name": "Critical throughput collapse",
            "metric": "throughput",
            "condition": "lt",
            "threshold": 1.0,
            "severity": "critical",
            "action_type": "alert_oncall",
            "cooldown_minutes": 5,
        },
    ],
    "llm_prompt": (
        "You are a payment systems reliability expert. Analyze the following "
        "metrics and rule violations for payment-related services. Consider "
        "common failure modes: gateway timeouts, database connection pool "
        "exhaustion, third-party payment provider degradation, and retry storms. "
        "Provide a JSON response with keys: analysis, root_cause, "
        "recommendation, confidence (0-1)."
    ),
    "notification_channels": ["in_app", "slack"],
}


# ---------------------------------------------------------------------------
# Configuration validation
# ---------------------------------------------------------------------------

_REQUIRED_FIELDS = {"agent_id"}

_VALID_METRICS = {"error_rate", "latency_p99", "latency_p50", "throughput"}
_VALID_CONDITIONS = {"gt", "lt", "gte", "lte"}
_VALID_SEVERITIES = {"critical", "high", "medium", "low"}


class ConfigValidationError(Exception):
    """Raised when a custom agent config fails validation."""

    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__(f"Config validation failed: {'; '.join(errors)}")


def validate_config(config: dict[str, object]) -> list[str]:
    """Validate a custom agent configuration dict.

    Returns a list of human-readable error strings.  An empty list means
    the configuration is valid.
    """
    errors: list[str] = []

    # Required top-level fields
    for field in _REQUIRED_FIELDS:
        if field not in config:
            errors.append(f"Missing required field: '{field}'")

    agent_id = config.get("agent_id")
    if agent_id is not None and (not isinstance(agent_id, str) or not agent_id.strip()):
        errors.append("'agent_id' must be a non-empty string")

    # target_services
    targets = config.get("target_services")
    if targets is not None:
        if not isinstance(targets, list):
            errors.append("'target_services' must be a list of strings")
        else:
            for i, t in enumerate(targets):
                if not isinstance(t, str) or not t.strip():
                    errors.append(
                        f"target_services[{i}] must be a non-empty string"
                    )

    # rules
    rules = config.get("rules")
    if rules is not None:
        if not isinstance(rules, list):
            errors.append("'rules' must be a list of rule objects")
        else:
            for i, rule in enumerate(rules):
                errors.extend(_validate_rule(rule, i))

    # notification_channels
    channels = config.get("notification_channels")
    if channels is not None:
        if not isinstance(channels, list):
            errors.append("'notification_channels' must be a list of strings")
        else:
            valid_channels = {"in_app", "slack", "email", "webhook"}
            for i, ch in enumerate(channels):
                if not isinstance(ch, str):
                    errors.append(
                        f"notification_channels[{i}] must be a string"
                    )
                elif ch not in valid_channels:
                    errors.append(
                        f"notification_channels[{i}]: unknown channel '{ch}' "
                        f"(valid: {', '.join(sorted(valid_channels))})"
                    )

    # llm_prompt
    prompt = config.get("llm_prompt")
    if prompt is not None and not isinstance(prompt, str):
        errors.append("'llm_prompt' must be a string")

    return errors


def _validate_rule(rule: object, index: int) -> list[str]:
    """Validate a single rule dict."""
    errors: list[str] = []
    prefix = f"rules[{index}]"

    if not isinstance(rule, dict):
        return [f"{prefix} must be a dict"]

    # name
    if "name" not in rule:
        errors.append(f"{prefix}: missing 'name'")
    elif not isinstance(rule["name"], str) or not rule["name"].strip():
        errors.append(f"{prefix}: 'name' must be a non-empty string")

    # metric
    metric = rule.get("metric")
    if metric is None:
        errors.append(f"{prefix}: missing 'metric'")
    elif metric not in _VALID_METRICS:
        errors.append(
            f"{prefix}: invalid metric '{metric}' "
            f"(valid: {', '.join(sorted(_VALID_METRICS))})"
        )

    # condition
    cond = rule.get("condition")
    if cond is None:
        errors.append(f"{prefix}: missing 'condition'")
    elif cond not in _VALID_CONDITIONS:
        errors.append(
            f"{prefix}: invalid condition '{cond}' "
            f"(valid: {', '.join(sorted(_VALID_CONDITIONS))})"
        )

    # threshold
    threshold = rule.get("threshold")
    if threshold is None:
        errors.append(f"{prefix}: missing 'threshold'")
    else:
        try:
            float(threshold)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            errors.append(f"{prefix}: 'threshold' must be a number")

    # severity (optional but validated)
    severity = rule.get("severity")
    if severity is not None and severity not in _VALID_SEVERITIES:
        errors.append(
            f"{prefix}: invalid severity '{severity}' "
            f"(valid: {', '.join(sorted(_VALID_SEVERITIES))})"
        )

    # cooldown_minutes (optional but validated)
    cooldown = rule.get("cooldown_minutes")
    if cooldown is not None:
        try:
            val = int(cooldown)  # type: ignore[arg-type]
            if val < 0:
                errors.append(f"{prefix}: 'cooldown_minutes' must be >= 0")
        except (TypeError, ValueError):
            errors.append(f"{prefix}: 'cooldown_minutes' must be an integer")

    return errors


# ---------------------------------------------------------------------------
# CustomAgentRegistry
# ---------------------------------------------------------------------------

class CustomAgentRegistry:
    """Manages custom agent instances.

    Stores agent configurations on disk (JSON) and registers / unregisters
    them with the platform's main AgentRegistry so the scheduler can
    pick them up.
    """

    def __init__(self) -> None:
        self._configs: dict[str, dict[str, object]] = {}
        self._agents: dict[str, CustomAgent] = {}

    # ----- public API -------------------------------------------------------

    def register_from_config(self, config: dict[str, object]) -> CustomAgent:
        """Validate config, create a CustomAgent, and register it.

        Raises:
            ConfigValidationError: if the config is invalid.
            ValueError: if an agent with the same ID is already registered.
        """
        errors = validate_config(config)
        if errors:
            raise ConfigValidationError(errors)

        agent_id = str(config["agent_id"])

        if agent_id in self._agents:
            raise ValueError(
                f"Custom agent '{agent_id}' is already registered. "
                f"Unregister it first or use update_config()."
            )

        # Check the main registry too
        if agent_registry.get(agent_id) is not None:
            raise ValueError(
                f"Agent ID '{agent_id}' conflicts with an existing agent "
                f"in the main registry."
            )

        agent = CustomAgent(config)
        self._agents[agent_id] = agent
        self._configs[agent_id] = deepcopy(config)

        # Register with the main agent registry
        agent_registry.register(agent)

        logger.info(
            "Custom agent registered: %s (%s) — %d rules, targets: %s",
            agent.name,
            agent_id,
            len(agent._rules),
            agent._target_patterns,
        )

        return agent

    def unregister(self, agent_id: str) -> bool:
        """Stop and remove a custom agent.

        Returns True if the agent was found and removed.
        """
        agent = self._agents.get(agent_id)
        if agent is None:
            return False

        # Stop the agent if running
        if agent.status == AgentStatus.RUNNING:
            agent.stop()

        # Remove from registries
        del self._agents[agent_id]
        self._configs.pop(agent_id, None)

        # Remove from main registry
        main_agent = agent_registry.get(agent_id)
        if main_agent is not None:
            # AgentRegistry doesn't have a remove method — set to stopped
            main_agent.stop()
            # Remove from the internal dict directly
            agent_registry._agents.pop(agent_id, None)

        # Remove persisted config file
        config_path = _CONFIG_DIR / f"{agent_id}.json"
        if config_path.exists():
            config_path.unlink()
            logger.info("Deleted config file for agent %s", agent_id)

        logger.info("Custom agent unregistered: %s", agent_id)
        return True

    def list_custom_agents(self) -> list[AgentInfo]:
        """Return AgentInfo for all registered custom agents."""
        return [agent.info for agent in self._agents.values()]

    def get_config(self, agent_id: str) -> dict[str, object] | None:
        """Return the raw config dict for a custom agent, or None."""
        config = self._configs.get(agent_id)
        if config is None:
            return None
        return deepcopy(config)

    def get_agent(self, agent_id: str) -> CustomAgent | None:
        """Return the CustomAgent instance, or None."""
        return self._agents.get(agent_id)

    def update_config(self, agent_id: str, config: dict[str, object]) -> bool:
        """Update a custom agent's configuration.

        The agent is stopped, unregistered, re-created with the new config,
        and re-registered.  Returns False if the agent is not found.

        Raises:
            ConfigValidationError: if the new config is invalid.
        """
        if agent_id not in self._agents:
            return False

        # Ensure the agent_id in the new config matches
        config["agent_id"] = agent_id

        errors = validate_config(config)
        if errors:
            raise ConfigValidationError(errors)

        old_agent = self._agents[agent_id]
        was_running = old_agent.status == AgentStatus.RUNNING

        # Remove old agent from both registries
        old_agent.stop()
        del self._agents[agent_id]
        self._configs.pop(agent_id, None)
        agent_registry._agents.pop(agent_id, None)

        # Create and register the new agent
        new_agent = CustomAgent(config)
        self._agents[agent_id] = new_agent
        self._configs[agent_id] = deepcopy(config)
        agent_registry.register(new_agent)

        if was_running:
            new_agent.start()

        logger.info("Custom agent config updated: %s", agent_id)
        return True

    # ----- persistence -------------------------------------------------------

    def save_to_storage(self, agent_id: str) -> None:
        """Persist the config for a single agent to disk."""
        config = self._configs.get(agent_id)
        if config is None:
            logger.warning("No config to save for agent %s", agent_id)
            return

        _CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        path = _CONFIG_DIR / f"{agent_id}.json"
        path.write_text(json.dumps(config, indent=2, default=str))
        logger.info("Saved config for agent %s to %s", agent_id, path)

    def save_all_to_storage(self) -> None:
        """Persist all custom agent configs to disk."""
        for agent_id in self._configs:
            self.save_to_storage(agent_id)

    def load_from_storage(self) -> None:
        """Load saved custom agent configs from disk and register them.

        Called at platform startup to restore previously configured agents.
        Agents are registered in STOPPED state; callers must explicitly start
        them if desired.
        """
        if not _CONFIG_DIR.exists():
            logger.info("No custom agent config directory found, skipping load")
            return

        loaded = 0
        failed = 0

        for path in sorted(_CONFIG_DIR.glob("*.json")):
            try:
                raw = json.loads(path.read_text())
                if not isinstance(raw, dict):
                    logger.warning("Skipping %s: not a JSON object", path)
                    failed += 1
                    continue

                agent_id = str(raw.get("agent_id", ""))
                if not agent_id:
                    logger.warning("Skipping %s: missing agent_id", path)
                    failed += 1
                    continue

                # Skip if already registered (e.g. from a prior load call)
                if agent_id in self._agents:
                    logger.debug("Agent %s already registered, skipping", agent_id)
                    continue

                self.register_from_config(raw)
                loaded += 1

            except ConfigValidationError as exc:
                logger.warning(
                    "Skipping %s: validation errors: %s", path, exc.errors
                )
                failed += 1
            except Exception:
                logger.exception("Failed to load custom agent config from %s", path)
                failed += 1

        logger.info(
            "Custom agent registry loaded: %d agents, %d failed",
            loaded, failed,
        )

    # ----- introspection -----------------------------------------------------

    @property
    def agent_count(self) -> int:
        """Number of registered custom agents."""
        return len(self._agents)

    @property
    def agent_ids(self) -> list[str]:
        """Sorted list of registered custom agent IDs."""
        return sorted(self._agents.keys())

    def __contains__(self, agent_id: str) -> bool:
        return agent_id in self._agents

    def __repr__(self) -> str:
        return (
            f"CustomAgentRegistry(agents={self.agent_count}, "
            f"ids={self.agent_ids})"
        )


# ---------------------------------------------------------------------------
# Singleton
# ---------------------------------------------------------------------------

custom_agent_registry = CustomAgentRegistry()
