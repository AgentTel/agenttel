"""One request floor for every SLO budget: fewer than ``MIN_REQUESTS`` in the window is "No data".

    enough_requests(counts) ──▶ measure.window_budget, status_reason, the budget chart and history
    a guard ──────────────────▶ no other request count is compared with a number of its own
"""

from __future__ import annotations

import ast
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import agenttel_server
from agenttel_server.data.storage import storage
from agenttel_server.models.slo import SloBudget, SloDefinition, SloType
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.slo import measure
from agenttel_server.platform.slo.charts import budget_history
from agenttel_server.platform.slo.reads import SloReading, budget_series
from agenttel_server.platform.slo.windows import Counts
from agenttel_server.platform.slo.zones import DEFAULT_LINES
from tests.sli_traffic import OPERATION, SERVICE, write_traffic

SERVER = Path(agenttel_server.__file__).parent
# Where a budget, its status or an agent's decision on it is worked out.
DECIDING = ("platform/slo", "agents/slo", "agents/error_budget")


def _slo(**update) -> SloDefinition:
    fields = {
        "id": str(uuid.uuid4()), "name": "n", "service_name": SERVICE, "operation_name": OPERATION,
        "slo_type": SloType.AVAILABILITY, "target": 0.99,
    }
    return SloDefinition(**{**fields, **update})


def _no_data() -> SloBudget:
    return SloBudget(slo_id="s", budget_remaining=1.0, burn_rate=None, has_data=False)


# --- the floor ---------------------------------------------------------------------------------------------------


def test_enough_requests_is_min_requests_and_min_requests_is_min_long_bad():
    from agenttel_server.platform.slo.windows import MIN_LONG_BAD, MIN_REQUESTS, enough_requests

    assert MIN_REQUESTS == MIN_LONG_BAD
    assert not enough_requests(Counts(total=4.99, bad=0.0))
    assert enough_requests(Counts(total=5.0, bad=0.0))
    assert not enough_requests(Counts(total=0.0, bad=0.0))
    assert not enough_requests(None)


def test_status_reason_says_stopped_serving_then_too_few_then_no_requests_and_an_unmeasurable_slo_first():
    three = Counts(total=3.0, bad=1.0)
    none = Counts(total=0.0, bad=0.0)

    assert measure.status_reason("no_data", _no_data(), [], stopped_serving=True, window=three) == "stopped_serving"
    assert measure.status_reason("no_data", _no_data(), [], stopped_serving=True, window=none) == "stopped_serving"
    assert measure.status_reason("no_data", _no_data(), [], window=three) == "too_few_requests"
    assert measure.status_reason("no_data", _no_data(), [], window=none) == "no_requests"
    assert measure.status_reason("no_data", _no_data(), []) == "no_requests"

    now = datetime.now(timezone.utc)
    reading = SloReading(slo_window=three, current=three, first_request=now - timedelta(days=2))
    measured = measure._measured(_slo(), reading, None, None, now, DEFAULT_LINES).budget
    assert (measured.has_data, measured.status, measured.status_reason) == (False, "no_data", "too_few_requests")
    quiet = SloReading(slo_window=three, current=three, stopped_serving=True)
    assert measure._measured(_slo(), quiet, None, None, now, DEFAULT_LINES).budget.status_reason == "stopped_serving"
    whole_service = _slo(operation_name="", slo_type=SloType.LATENCY, target=300.0)
    assert whole_service.unmeasurable_reason == "needs_operation"
    for unmeasurable in (reading, quiet, SloReading(slo_window=none, current=none)):
        budget = measure._measured(whole_service, unmeasurable, None, None, now, DEFAULT_LINES).budget
        assert budget.status_reason == "needs_operation"


# --- budget points over a window ---------------------------------------------------------------------------------


async def test_a_window_of_three_requests_has_no_budget_point_in_the_history_or_on_the_chart(
    memory_telemetry_store, client,
):
    """Three good requests in the last few hours: every hourly point of the Error Budget agent's history and every
    point of the budget chart is None ("No data"), never a full budget, and the chart's point now is GET budget's."""
    from agenttel_server.api.slos import _measure_and_save

    now = datetime.now(timezone.utc)
    slo = _slo()
    await storage.save_slo(slo)
    for hours in (5, 4, 3):
        await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1.0, at=now - timedelta(hours=hours))

    hourly = (await budget_series(get_tenant_id(), [slo], now))[slo.id]
    assert [point["budget_remaining"] for point in hourly] == [None, None, None]

    chart = await budget_history(get_tenant_id(), slo, now)
    assert chart.points
    assert [point.at for point in chart.points if point.budget_remaining is not None] == []

    await _measure_and_save(slo)
    got = (await client.get(f"/api/slos/{slo.id}/budget")).json()["data"]
    assert got["budget"] is None and chart.points[-1].budget_remaining is None
    assert got["status_reason"] == "too_few_requests"


# --- the guard ---------------------------------------------------------------------------------------------------


def _is_total(node: ast.AST) -> bool:
    return (isinstance(node, ast.Attribute) and node.attr == "total") or (isinstance(node, ast.Name) and node.id == "total")


def _is_number(node: ast.AST) -> bool:
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        node = node.operand
    return isinstance(node, ast.Constant) and type(node.value) in (int, float)


def test_no_request_count_is_compared_with_a_number_of_its_own():
    """A request floor is MIN_REQUESTS (windows.enough_requests), never a literal: comparing a ``total`` with 0
    says whether there were requests at all, and any other number would be a second floor."""
    found = []
    for folder in DECIDING:
        for path in sorted((SERVER / folder).rglob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
                if not isinstance(node, ast.Compare):
                    continue
                operands = [node.left, *node.comparators]
                if not any(_is_total(o) for o in operands):
                    continue
                numbers = [o for o in operands if _is_number(o)]
                if any(ast.literal_eval(o) != 0 for o in numbers):
                    found.append(f"{path.relative_to(SERVER)}:{node.lineno}: {ast.unparse(node)}")
    assert found == []
