"""Custom agent — configurable agent template driven by JSON/dict configuration.

Teams can create domain-specific agents by providing a configuration dict
that defines target services, threshold rules, notification preferences,
and optional custom LLM prompts.  No Python code required.
"""

from __future__ import annotations

import fnmatch
import logging
from datetime import datetime, timedelta, timezone
from enum import Enum

from ulid import ULID

from agenttel_server.agents.base import BaseAgent
from agenttel_server.agents.coordinator import AgentMessage, coordinator
from agenttel_server.agents.llm_helpers import parse_and_validate
from agenttel_server.agents.memory import AgentMemory
from agenttel_server.agents.schemas import CustomAgentAnalysis
from agenttel_server.core.approval import approval_workflow
from agenttel_server.core.audit import audit_logger
from agenttel_server.core.notifications import notification_service
from agenttel_server.core.policy import PolicyDecision, policy_engine
from agenttel_server.data.query import query_engine
from agenttel_server.llm.base import get_provider_for_scope, log_llm_fallback
from agenttel_server.models.agent import AgentAction
from agenttel_server.platform.context import get_tenant_id, in_dry_run
from agenttel_server.platform.notifications import inbox_severity
from agenttel_server.platform.telemetry.server_values import LATENCIES, server_first
from agenttel_server.ws.events import event_bus

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Configuration enums and types
# ---------------------------------------------------------------------------

class MetricKind(str, Enum):
    """Metric types a rule can reference."""

    ERROR_RATE = "error_rate"
    LATENCY_P99 = "latency_p99"
    LATENCY_P50 = "latency_p50"
    THROUGHPUT = "throughput"


class Condition(str, Enum):
    """Comparison operators for rule evaluation."""

    GT = "gt"
    LT = "lt"
    GTE = "gte"
    LTE = "lte"


class RuleSeverity(str, Enum):
    """Severity levels for triggered rules."""

    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


# Mapping from MetricKind to the storage metric key(s) used by query_engine
_METRIC_KEY_MAP: dict[MetricKind, str] = {
    MetricKind.ERROR_RATE: "error_rate",
    MetricKind.LATENCY_P99: "latency_p99_ms",
    MetricKind.LATENCY_P50: "latency_p50_ms",
    MetricKind.THROUGHPUT: "throughput_rpm",
}

# Default system prompt used when no custom prompt is supplied
_DEFAULT_CUSTOM_AGENT_PROMPT = (
    "You are an observability agent monitoring specific services. "
    "Analyze the following metrics and triggered rule violations. "
    "Provide a brief root-cause hypothesis and a recommended action. "
    "Respond in JSON with keys: analysis, root_cause, recommendation, confidence (0-1)."
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _evaluate_condition(value: float, condition: Condition, threshold: float) -> bool:
    """Return True if the value satisfies the condition against the threshold."""
    if condition == Condition.GT:
        return value > threshold
    if condition == Condition.LT:
        return value < threshold
    if condition == Condition.GTE:
        return value >= threshold
    if condition == Condition.LTE:
        return value <= threshold
    return False


def _parse_rule(raw: dict[str, object]) -> dict[str, object] | None:
    """Validate and normalise a single rule dict.

    Returns the cleaned rule dict or None if the rule is invalid.
    """
    required = {"name", "metric", "condition", "threshold"}
    if not required.issubset(raw.keys()):
        logger.warning("Rule missing required fields: %s", raw)
        return None

    try:
        metric = MetricKind(str(raw["metric"]))
        condition = Condition(str(raw["condition"]))
        threshold = float(raw["threshold"])  # type: ignore[arg-type]
    except (ValueError, TypeError) as exc:
        logger.warning("Invalid rule value: %s — %s", raw, exc)
        return None

    severity_str = str(raw.get("severity", "medium"))
    try:
        severity = RuleSeverity(severity_str)
    except ValueError:
        severity = RuleSeverity.MEDIUM

    return {
        "name": str(raw["name"]),
        "metric": metric,
        "condition": condition,
        "threshold": threshold,
        "severity": severity,
        "action_type": str(raw.get("action_type", "custom_alert")),
        "cooldown_minutes": int(raw.get("cooldown_minutes", 5)),  # type: ignore[arg-type]
    }


def _matches_pattern(service_name: str, patterns: list[str]) -> bool:
    """Return True if *service_name* is one of the patterns, or matches one as a glob.

    As it is first: a service whose own name has a glob character, such as ``web [eu]``, can be named.
    """
    return service_name in patterns or any(fnmatch.fnmatch(service_name, pat) for pat in patterns)


# ---------------------------------------------------------------------------
# CustomAgent
# ---------------------------------------------------------------------------

class CustomAgent(BaseAgent):
    """A fully configurable agent driven by a JSON/dict configuration.

    Configuration shape::

        {
            "agent_id": "payment-health",
            "name": "Payment Health Agent",
            "description": "Monitors payment services for latency and error spikes",
            "target_services": ["payment-*", "checkout-*"],
            "rules": [
                {
                    "name": "High error rate",
                    "metric": "error_rate",
                    "condition": "gt",
                    "threshold": 0.05,
                    "severity": "critical",
                    "action_type": "alert_oncall",
                    "cooldown_minutes": 10
                },
                ...
            ],
            "llm_prompt": "Analyze payment flow health ...",
            "notification_channels": ["in_app", "slack"]
        }
    """

    audits_own_actions = True  # act() logs every path; execute() is BaseAgent's

    def __init__(self, config: dict[str, object]) -> None:
        agent_id = str(config["agent_id"])
        name = str(config.get("name", agent_id))
        description = str(config.get("description", f"Custom agent: {name}"))

        super().__init__(
            agent_id=agent_id, name=name, description=description,
        )

        # Parsed configuration
        self._raw_config = config
        self._target_patterns: list[str] = [
            str(p) for p in (config.get("target_services") or ["*"])
            if isinstance(config.get("target_services"), list)
        ] or ["*"]
        self._rules = self._parse_rules(config.get("rules", []))
        self._llm_prompt: str = str(
            config.get("llm_prompt", _DEFAULT_CUSTOM_AGENT_PROMPT)
        )
        self._notification_channels: list[str] = [
            str(ch) for ch in (config.get("notification_channels") or ["in_app"])
            if isinstance(config.get("notification_channels"), list)
        ] or ["in_app"]

        # Internal state
        self.memory = AgentMemory(agent_id)
        # Per tenant: one agent object serves them all, and a firing in one is nothing to another.
        self._last_fired_by_tenant: dict[str, dict[str, datetime]] = {}
        self._fire_counts_by_tenant: dict[str, dict[str, int]] = {}
        self._false_positives_by_tenant: dict[str, dict[str, int]] = {}

        coordinator.register_handler(self.id, self.handle_message)

    @property
    def _last_fired(self) -> dict[str, datetime]:
        """The current tenant's: rule_key -> last fire time."""
        return self._last_fired_by_tenant.setdefault(self._get_tenant_id(), {})

    @property
    def _fire_counts(self) -> dict[str, int]:
        """The current tenant's: rule_key -> total fire count."""
        return self._fire_counts_by_tenant.setdefault(self._get_tenant_id(), {})

    @property
    def _false_positives(self) -> dict[str, int]:
        """The current tenant's: rule_key -> FP count."""
        return self._false_positives_by_tenant.setdefault(self._get_tenant_id(), {})

    # ----- config helpers ---------------------------------------------------

    @staticmethod
    def _parse_rules(raw_rules: object) -> list[dict[str, object]]:
        """Parse and validate the rules list from the configuration."""
        if not isinstance(raw_rules, list):
            return []
        parsed: list[dict[str, object]] = []
        for raw in raw_rules:
            if isinstance(raw, dict):
                rule = _parse_rule(raw)
                if rule is not None:
                    parsed.append(rule)
        return parsed

    @property
    def raw_config(self) -> dict[str, object]:
        """Return the original configuration dict."""
        return dict(self._raw_config)

    # ------------------------------------------------------------------
    # observe: query metrics for target services only
    # ------------------------------------------------------------------

    async def observe(self) -> dict[str, object]:
        """Gather current metrics for all operations on matched services."""
        services = await query_engine.list_services()
        if not services:
            return {}

        matched_services = [
            svc for svc in services
            if _matches_pattern(svc.name, self._target_patterns)
        ]
        if not matched_services:
            logger.debug(
                "Agent %s: no services match patterns %s",
                self.id, self._target_patterns,
            )
            return {}

        observations: list[dict[str, object]] = []
        for svc in matched_services:
            operations = await query_engine.get_operations(svc.name)
            for op in operations:
                metrics = await query_engine.get_operation_metrics(svc.name, op.name)
                if metrics:
                    observations.append({
                        "service": svc.name,
                        "operation": op.name,
                        "tier": svc.tier,
                        **metrics,
                    })

        return {
            "observations": observations,
            "matched_service_count": len(matched_services),
            "observation_count": len(observations),
        }

    # ------------------------------------------------------------------
    # reason: evaluate rules, optionally consult LLM
    # ------------------------------------------------------------------

    async def reason(self, observations: dict[str, object]) -> dict[str, object]:
        """Evaluate rules against observations; use LLM for deeper analysis."""
        obs_list = observations.get("observations", [])
        if not isinstance(obs_list, list) or not obs_list:
            return {"violations": [], "llm_analysis": None}

        violations: list[dict[str, object]] = []

        for entry in obs_list:
            for rule in self._rules:
                metric_kind: MetricKind = rule["metric"]  # type: ignore[assignment]
                storage_key = _METRIC_KEY_MAP.get(metric_kind)
                if storage_key is None:
                    continue

                # The server's figure first. A latency with no figure decides nothing: 0 ms
                # would pass every "under" rule. Other metrics read 0 when absent, as before.
                found = server_first(entry, storage_key)
                if found is None and storage_key in LATENCIES:
                    continue
                value = found if found is not None else 0.0
                condition: Condition = rule["condition"]  # type: ignore[assignment]
                threshold: float = rule["threshold"]  # type: ignore[assignment]

                if _evaluate_condition(value, condition, threshold):
                    violations.append({
                        "rule_name": rule["name"],
                        "service": entry["service"],
                        "operation": entry["operation"],
                        "metric": metric_kind.value,
                        "value": value,
                        "threshold": threshold,
                        "condition": condition.value,
                        "severity": rule["severity"],
                        "action_type": rule["action_type"],
                        "cooldown_minutes": rule["cooldown_minutes"],
                    })

        # Optional LLM analysis for non-trivial violations
        llm_analysis: dict[str, object] | None = None
        if violations:
            llm_analysis = await self._llm_analyze(obs_list, violations)

        return {"violations": violations, "llm_analysis": llm_analysis}

    async def _llm_analyze(
        self,
        observations: list[dict[str, object]],
        violations: list[dict[str, object]],
    ) -> dict[str, object] | None:
        """Use the LLM to provide deeper analysis of the violations: its reply as CustomAgentAnalysis reads it
        (its words with no link or image URL), or None when it doesn't read as one."""
        try:
            llm = get_provider_for_scope("background")
            response = await llm.analyze(
                system_prompt=self._llm_prompt,
                data={
                    "agent_id": self.id,
                    "observations": observations,
                    "violations": violations,
                },
                question=(
                    "Analyze these rule violations and provide a JSON response with "
                    "keys: analysis (string), root_cause (string), "
                    "recommendation (string), confidence (float 0-1)."
                ),
            )
            validated = parse_and_validate(response.content, CustomAgentAnalysis)
            return validated.model_dump() if validated is not None else None
        except Exception as e:
            log_llm_fallback(logger, f"Agent {self.id}: LLM analysis failed, continuing without", e)
            return None

    # ------------------------------------------------------------------
    # decide: create actions for triggered rules respecting cooldowns
    # ------------------------------------------------------------------

    async def decide(self, analysis: dict[str, object]) -> list[AgentAction]:
        """Generate AgentActions for each violation that is not in cooldown."""
        violations = analysis.get("violations", [])
        if not isinstance(violations, list) or not violations:
            return []

        llm_analysis = analysis.get("llm_analysis")
        now = datetime.now(timezone.utc)
        actions: list[AgentAction] = []

        for v in violations:
            rule_key = f"{v['rule_name']}::{v['service']}::{v['operation']}"
            cooldown = timedelta(minutes=int(v.get("cooldown_minutes", 5)))
            # Under record-only a cooldown of its own: an alert only recorded didn't fire
            # (it still waits out the cooldown of one that really did).
            cooldown_key = self.cadence_key(rule_key)
            last_fired = self.cadence_stamp(rule_key, self._last_fired)

            if last_fired is not None and (now - last_fired) < cooldown:
                logger.debug(
                    "Agent %s: rule %s still in cooldown, skipping",
                    self.id, rule_key,
                )
                continue

            severity_label = str(v.get("severity", "medium"))
            if isinstance(v.get("severity"), RuleSeverity):
                severity_label = v["severity"].value  # type: ignore[union-attr]

            # Build the description with LLM insight when available
            llm_note = ""
            if isinstance(llm_analysis, dict) and llm_analysis.get("recommendation"):
                llm_note = f" LLM recommendation: {llm_analysis['recommendation']}"

            description = (
                f"[{severity_label.upper()}] Rule '{v['rule_name']}' triggered on "
                f"{v['service']}/{v['operation']}: "
                f"{v['metric']} = {v['value']} {v['condition']} {v['threshold']}."
                f"{llm_note}"
            )

            action = AgentAction(
                id=str(ULID()),
                agent_id=self.id,
                action_type=str(v.get("action_type", "custom_alert")),
                description=description,
                params={
                    "rule_name": v["rule_name"],
                    "service": v["service"],
                    "operation": v["operation"],
                    "metric": v["metric"],
                    "value": v["value"],
                    "threshold": v["threshold"],
                    "condition": v["condition"],
                    "severity": severity_label,
                    "llm_analysis": llm_analysis or {},
                },
                tenant_id=get_tenant_id(),
            )
            actions.append(action)

            # Record firing (an alert only recorded under record-only doesn't count as one,
            # and nothing in a dry run does)
            if in_dry_run():
                continue
            self._last_fired[cooldown_key] = now
            action.stamps.append(cooldown_key)
            if not self.records_only_for_tenant:
                self._fire_counts[rule_key] = self._fire_counts.get(rule_key, 0) + 1

        return actions

    async def take_back_stamps(self, action: AgentAction) -> None:
        """A rule's cooldown lives on the agent, not in its memory, and an alert that never
        happened isn't one of its fires (only a real one is counted, under the real key)."""
        for key in action.stamps:
            self._last_fired.pop(key, None)
            if self._fire_counts.get(key, 0) > 0:
                self._fire_counts[key] -= 1

    # ------------------------------------------------------------------
    # act: route through PolicyEngine, execute, audit, notify
    # ------------------------------------------------------------------

    async def act(self, action: AgentAction) -> AgentAction:
        """Execute action through the policy engine, audit, and notify."""
        decision = policy_engine.evaluate(action, self.config.policy)

        if decision == PolicyDecision.RECORD_ONLY:
            return await self.record_only(action)

        # A rate-limited action is refused as a denied one is: nothing runs and nobody is asked
        if decision in (PolicyDecision.DENY, PolicyDecision.RATE_LIMITED):
            action.status = "denied"
            action.result = "Action denied by policy"
            await audit_logger.log_action(
                agent_id=self.id,
                action_type=action.action_type,
                description=action.description,
                input_data=action.params,
                status="denied",
            )
            return action

        if decision == PolicyDecision.REQUIRE_APPROVAL:
            request = await approval_workflow.create_request(
                agent_id=self.id,
                action_id=action.id,
                action_type=action.action_type,
                description=action.description,
                reasoning=str(action.params.get("llm_analysis", action.description)),
                risk_level=str(action.params.get("severity", "medium")),
                params=action.params,
            )
            action.status = "pending_approval"
            action.result = (
                f"Approval request {request.id} created, awaiting human review"
            )
            await audit_logger.log_action(
                agent_id=self.id,
                action_type=action.action_type,
                description=action.description,
                input_data=action.params,
                status="pending_approval",
            )
            return action

        # AUTO_APPROVE — execute and notify
        action.status = "executed"
        action.executed_at = datetime.now(timezone.utc)
        action.result = (
            f"Rule '{action.params.get('rule_name', 'unknown')}' alert fired for "
            f"{action.params.get('service', '?')}/{action.params.get('operation', '?')}"
        )

        await audit_logger.log_action(
            agent_id=self.id,
            action_type=action.action_type,
            description=action.description,
            input_data=action.params,
            output_data={"result": action.result},
            status="executed",
        )

        try:
            await event_bus.publish(
                "custom_agent_alert",
                {
                    "agent_id": self.id,
                    "action_id": action.id,
                    "action_type": action.action_type,
                    "rule_name": action.params.get("rule_name", ""),
                    "service": action.params.get("service", ""),
                    "operation": action.params.get("operation", ""),
                    "severity": action.params.get("severity", "medium"),
                    "metric": action.params.get("metric", ""),
                    "value": action.params.get("value", 0),
                    "threshold": action.params.get("threshold", 0),
                },
                agent_id=self.id,
            )
        except Exception:
            logger.warning("Agent %s: failed to publish alert event", self.id, exc_info=True)

        # Notify through configured channels
        await self._send_notifications(action)

        return action

    async def _send_notifications(self, action: AgentAction) -> None:
        """Send notifications to all configured channels, without waiting for a server a tenant named."""
        severity = str(action.params.get("severity", "medium")).upper()
        subject = (
            f"[{severity}] {self.name}: {action.params.get('rule_name', 'Alert')}"
        )
        body = action.description

        for channel in self._notification_channels:
            try:
                await notification_service.send_later(
                    channel_type=channel,
                    recipient="ops-team",
                    subject=subject,
                    body=body,
                    event_type="agent_action",
                    severity=inbox_severity(severity),
                    link=f"/agents/{self.id}",
                )
            except Exception:
                logger.warning(
                    "Agent %s: failed to send notification via %s",
                    self.id, channel,
                    exc_info=True,
                )

    # ------------------------------------------------------------------
    # learn: track rule firing history and false positive rates
    # ------------------------------------------------------------------

    async def learn(self, actions: list[AgentAction]) -> None:
        """Record action outcomes and track rule-firing statistics."""
        for action in actions:
            rule_key = (
                f"{action.params.get('rule_name', '')}::"
                f"{action.params.get('service', '')}::"
                f"{action.params.get('operation', '')}"
            )
            await self.memory.append_to_list("actions", {
                "action_id": action.id,
                "action_type": action.action_type,
                "rule_name": action.params.get("rule_name", ""),
                "service": action.params.get("service", ""),
                "operation": action.params.get("operation", ""),
                "severity": action.params.get("severity", "medium"),
                "status": action.status,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            })

            # Persist cumulative statistics
            await self.memory.set(
                f"fire_count::{rule_key}",
                self._fire_counts.get(rule_key, 0),
            )
            await self.memory.set(
                f"false_positives::{rule_key}",
                self._false_positives.get(rule_key, 0),
            )

        # Persist aggregate statistics summary
        total_fires = sum(self._fire_counts.values())
        total_fps = sum(self._false_positives.values())
        fp_rate = total_fps / total_fires if total_fires > 0 else 0.0
        await self.memory.set("stats", {
            "total_rule_fires": total_fires,
            "total_false_positives": total_fps,
            "false_positive_rate": round(fp_rate, 4),
            "last_updated": datetime.now(timezone.utc).isoformat(),
        })

    def mark_false_positive(self, rule_name: str, service: str, operation: str) -> None:
        """Mark the most recent firing of a rule as a false positive.

        Called externally (e.g. via an API endpoint) when ops marks an alert as FP.
        """
        rule_key = f"{rule_name}::{service}::{operation}"
        self._false_positives[rule_key] = self._false_positives.get(rule_key, 0) + 1
        logger.info(
            "Agent %s: rule %s marked as false positive (total FP: %d)",
            self.id, rule_key, self._false_positives[rule_key],
        )

    def get_rule_stats(self) -> dict[str, object]:
        """Return current rule-firing statistics."""
        stats: dict[str, object] = {}
        all_keys = set(self._fire_counts.keys()) | set(self._false_positives.keys())
        for key in sorted(all_keys):
            fires = self._fire_counts.get(key, 0)
            fps = self._false_positives.get(key, 0)
            stats[key] = {
                "fire_count": fires,
                "false_positives": fps,
                "false_positive_rate": round(fps / fires, 4) if fires > 0 else 0.0,
            }
        return stats

    # ------------------------------------------------------------------
    # handle_message: inter-agent communication
    # ------------------------------------------------------------------

    async def handle_message(self, message: AgentMessage) -> dict[str, object]:
        """Handle queries from other agents."""
        if message.query == "status":
            return {
                "agent_id": self.id,
                "status": self.status.value,
                "target_services": self._target_patterns,
                "rules_count": len(self._rules),
                "stats": self.get_rule_stats(),
            }
        if message.query == "rule_stats":
            return self.get_rule_stats()
        return {"error": f"Unknown query: {message.query}"}
