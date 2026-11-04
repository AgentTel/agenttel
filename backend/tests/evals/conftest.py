"""Eval-specific fixtures — scenario loading and storage seeding.

These fixtures extend the base test infrastructure (testcontainers, storage
truncation) with helpers for loading YAML scenario definitions and seeding
storage with their data.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml
from ulid import ULID

from agenttel_server.data.storage import storage
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import SloDefinition, SloType
from agenttel_server.platform.telemetry_store import telemetry_store
from tests.sli_traffic import write_traffic

SCENARIOS_DIR = Path(__file__).parent / "scenarios"


@pytest.fixture(autouse=True)
def fail_if_llm_failed():
    """Fail the eval if an LLM call failed during the test.

    Agents fall back to heuristics when the LLM fails, so a broken LLM still
    produces proposals and the eval would quietly measure the heuristic instead
    of the model's judgment. That went unnoticed for 60+ days in 2026.
    """
    from agenttel_server.platform.llm.base import get_provider
    from agenttel_server.platform.llm.killswitch import get_killswitch

    killswitch = get_killswitch()
    killswitch.reset()
    provider = get_provider()
    failed_before = getattr(getattr(provider, "metrics", None), "failed_calls", 0)

    yield

    status = killswitch.status()
    failed_after = getattr(getattr(provider, "metrics", None), "failed_calls", 0)
    if status["disabled"] or failed_after > failed_before:
        pytest.fail(
            "An LLM call failed during this eval, so the agent fell back to "
            "heuristics and the result does not measure LLM judgment. "
            f"Killswitch: {status['reason'] or 'not tripped'}"
        )


def load_scenarios(filename: str) -> list[dict]:
    """Load scenario definitions from a YAML file."""
    with open(SCENARIOS_DIR / filename) as f:
        return yaml.safe_load(f)["scenarios"]


@pytest.fixture
def seed_scenario():
    """Fixture that returns a coroutine to seed storage from a scenario definition.

    Handles services, operations, metrics, and (optionally) existing SLOs.
    """

    async def _seed(scenario: dict) -> None:
        seed_data = scenario["seed"]
        now = datetime.now(timezone.utc)

        for svc_def in seed_data.get("services", []):
            svc = Service(
                name=svc_def["name"],
                tier=svc_def.get("tier", "standard"),
                first_seen=now,
                last_seen=now,
            )
            await storage.save_service(svc)

            for op_def in svc_def.get("operations", []):
                op = Operation(
                    name=op_def["name"],
                    service_name=svc_def["name"],
                    last_seen=now,
                )
                await storage.save_operation(op)
                await storage.record_metrics(
                    svc_def["name"],
                    op_def["name"],
                    op_def["metrics"],
                )

        # Spans, for what's read from the store rather than the metrics: a proposal's floor,
        # its share and its reasons. Every hour of the last ``hours`` gets the same traffic.
        for traffic in seed_data.get("spans", []):
            for hour in range(1, int(traffic.get("hours", 72))):
                await write_traffic(
                    telemetry_store, traffic["service"], traffic["operation"], requests=traffic["requests"],
                    latency_ms=traffic["latency_ms"], errors=traffic.get("errors", 0.0), at=now - timedelta(hours=hour, minutes=1),
                )

        # Seed existing SLOs (for "already covered" scenarios). Each gets its own id: ids are unique
        # across tenants, and saving one another tenant holds changes nothing, so a scenario seeded
        # twice in one database (each test is its own tenant) would lose its SLO the second time.
        for slo_def in seed_data.get("existing_slos", []):
            slo = SloDefinition(
                id=str(ULID()),
                name=f"{slo_def['service_name']}-{slo_def['slo_type']}",
                service_name=slo_def["service_name"],
                operation_name=slo_def["operation_name"],
                slo_type=SloType(slo_def["slo_type"]),
                target=slo_def["target"],
            )
            await storage.save_slo(slo)

    return _seed
