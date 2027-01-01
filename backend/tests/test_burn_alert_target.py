"""A burn alert names its SLO's target, so the alerts of two SLOs on one operation read apart.

    observe()'s budget ──▶ the alert's entry (statement_short) ──▶ its title and body, for the bell and each channel
    the stored SLO, for an entry decided without one ───────────▶ its line in the activity

Before, an SLO at 99% and one at 95.5% on GET /items/{item_id} both read "GET /items/{item_id} on items-api is
burning its availability budget".
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents.slo.handlers import (
    burn_alert_line,
    burn_alert_notice,
    execute_burn_rate_alert,
    suggestion_line,
)
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentAction
from agenttel_server.models.audit import AuditQuery
from agenttel_server.models.slo import SloDefinition, SloType
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.gate_scope import in_the_gate
from agenttel_server.platform.slo.definition import with_definition
from tests.alert_text import figures_of
from tests.sli_traffic import OPERATION, SERVICE, save_slo, seed_operation, write_traffic

FIGURES = "urning at 15× over the last hour, with 62.0% of its budget left. Severity: critical."


def _entry(target: str | None, operation: str | None = "GET /cart", slo_type: str | None = "availability", **over) -> dict:
    """One SLO's entry in an alert, as the SLO agent decides it."""
    return {
        "slo_id": str(uuid.uuid4()), "slo_name": "n", "service": "checkout", "operation": operation, "slo_type": slo_type,
        "burn_rate": 14.4, "budget_remaining": 0.62, "severity": "critical",
        "alert_window": {"long_window_hours": 1, "long_avg_burn_rate": 15.0},
        **({"statement_short": target} if target else {}), **over,
    }


@pytest.mark.parametrize(("entry", "title", "name"), [
    (_entry("99%"), "GET /cart on checkout is burning its availability budget (99%)", "GET /cart availability (99%)"),
    (_entry("95.5%"), "GET /cart on checkout is burning its availability budget (95.5%)", "GET /cart availability (95.5%)"),
    (
        _entry("99% under 250 ms", slo_type="latency"),
        "GET /cart on checkout is burning its latency budget (99% under 250 ms)", "GET /cart latency (99% under 250 ms)",
    ),
    (_entry("99%", None), "checkout is burning its availability budget (99%)", "checkout availability (99%)"),
], ids=["99%", "95.5%", "latency", "whole service"])
def test_the_title_and_the_line_name_the_target(entry, title, name):
    named, body = burn_alert_notice([entry], "critical")
    assert (named, figures_of(body)) == (title, f"B{FIGURES}")
    assert burn_alert_line([entry], "critical") == f"{name} is b{FIGURES}"


@pytest.mark.parametrize("target", [None, "Unreadable target"])
def test_with_no_target_to_name_the_words_are_as_before(target):
    """Guard: no empty brackets, and no "(Unreadable target)"."""
    entry = _entry(target)

    assert burn_alert_notice([entry], "critical")[0] == "GET /cart on checkout is burning its availability budget"
    assert burn_alert_line([entry], "critical") == f"GET /cart availability is b{FIGURES}"


def test_the_others_burning_are_named_with_theirs():
    entries = [_entry("99%"), _entry("99% under 250 ms", slo_type="latency"), _entry("99.9%", None)]

    title, body = burn_alert_notice(entries[:2], "critical")
    assert title == "GET /cart on checkout is burning its availability budget (99%)"
    assert figures_of(body) == f"B{FIGURES} Also burning: GET /cart latency (99% under 250 ms)."

    named = (
        f"GET /cart availability (99%) is b{FIGURES} "
        "Also burning: GET /cart latency (99% under 250 ms), checkout availability (99.9%)."
    )
    title, body = burn_alert_notice(entries, "critical")
    assert (title, figures_of(body)) == ("3 SLOs on checkout are burning their budgets", named)
    assert burn_alert_line(entries, "critical") == named


def test_a_suggestions_line_is_as_before():
    """Guard: it says the target itself, so its name carries none."""
    params = {**_entry("99%"), "current_target": 0.99, "suggested_target": 0.995}

    assert "(99%)" not in suggestion_line(params, tighter=True)


async def _raise(agent, *entries: dict) -> tuple[str, str]:
    """The alert these entries raise: its title, and its line in the activity."""
    action = AgentAction(
        id=str(uuid.uuid4()), agent_id=agent.id, action_type="burn_rate_alert", description="d",
        params={**entries[0], "slos": list(entries)}, tenant_id=get_tenant_id(),
    )
    with in_the_gate(agent.id):
        await execute_burn_rate_alert(agent.id, agent.memory, action)
    [record] = await storage.list_notifications(limit=None)
    [row] = (await storage.query_audit_entries(AuditQuery(action_types=("burn_rate_alert",)), limit=5)).entries
    return record.subject, row.description


async def _stored(slo_type: SloType, target: float, objective: float) -> SloDefinition:
    slo = with_definition(await save_slo(slo_type, target), objective=objective)
    await storage.save_slo(slo)
    return slo


async def test_an_alert_decided_before_it_carried_its_target_reads_it_from_the_slo(heuristic_slo_agent):
    slo = await _stored(SloType.LATENCY, 250.0, 0.99)

    title, line = await _raise(heuristic_slo_agent, _entry(None, slo_type="latency", slo_id=slo.id))

    assert title == "GET /cart on checkout is burning its latency budget (99% under 250 ms)"
    assert line == f"GET /cart latency (99% under 250 ms) is b{FIGURES}"


async def test_an_alert_names_the_target_it_fired_for(heuristic_slo_agent):
    """The SLO's target was changed since: the alert is about the one that burned."""
    slo = await _stored(SloType.AVAILABILITY, 0.95, 0.95)

    title, _ = await _raise(heuristic_slo_agent, _entry("99%", slo_id=slo.id))

    assert title == "GET /cart on checkout is burning its availability budget (99%)"


async def test_an_alert_whose_slo_is_gone_names_no_target(heuristic_slo_agent):
    """Guard."""
    title, line = await _raise(heuristic_slo_agent, _entry(None))

    assert title == "GET /cart on checkout is burning its availability budget"
    assert line == f"GET /cart availability is b{FIGURES}"


async def test_two_slos_on_one_operation_read_apart(heuristic_slo_agent, memory_telemetry_store):
    """From the store, as the agent runs."""
    await seed_operation()
    for objective in (0.99, 0.955):
        await _stored(SloType.AVAILABILITY, objective, objective)
    now = datetime.now(timezone.utc)
    for minutes in range(1, 60, 4):
        await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=900, at=now - timedelta(minutes=minutes))

    [action] = [a for a in await heuristic_slo_agent.run_cycle() if a.action_type == "burn_rate_alert"]

    assert {entry.get("statement_short") for entry in action.params["slos"]} == {"99%", "95.5%"}
    [record] = [n for n in await storage.list_notifications(limit=None) if n.event_type == "slo_alert"]
    assert record.subject == f"{OPERATION} on {SERVICE} is burning its availability budget (99%)"
    assert figures_of(record.body).endswith(f" Also burning: {OPERATION} availability (95.5%).")
