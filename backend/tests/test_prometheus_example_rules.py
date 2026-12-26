"""examples/prometheus: every metric its rules and README name is one the backend exports (platform/prometheus.py),
and the rules alert on an agent that stops finishing cycles and on the metrics going missing. promtool checks the
rules' syntax and runs their own tests (README.md); this keeps their names in step with the code."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from agenttel_server.platform import prometheus

EXAMPLES = Path(__file__).resolve().parents[2] / "examples" / "prometheus"
METRIC = re.compile(r"\bagenttel_[a-z_]+")


def _exported() -> set[str]:
    names = set()
    for value in vars(prometheus).values():
        describe = getattr(value, "describe", None)
        if callable(describe) and hasattr(value, "_name"):
            for family in describe():
                names.add(family.name)
                names.add(f"{family.name}_total")  # a counter's family drops _total
    return names


def _rules() -> dict[str, dict]:
    doc = yaml.safe_load((EXAMPLES / "agenttel-agents.rules.yml").read_text())
    return {rule["alert"]: rule for group in doc["groups"] for rule in group["rules"]}


def test_every_metric_the_examples_name_is_exported():
    exported = _exported()
    for name in ("agenttel-agents.rules.yml", "agenttel-agents.rules.test.yml", "README.md"):
        named = set(METRIC.findall((EXAMPLES / name).read_text()))
        assert named, name
        assert named <= exported, (name, named - exported)


def test_the_rules_watch_last_success_from_outside():
    rules = _rules()
    stalled = rules["AgentTelAgentNotFinishingCycles"]
    assert "agenttel_agent_last_success_timestamp_seconds" in stalled["expr"]
    assert "by (agent)" in stalled["expr"] and stalled.get("for")
    assert "absent(agenttel_agent_last_success_timestamp_seconds)" in rules["AgentTelAgentMetricsMissing"]["expr"]
