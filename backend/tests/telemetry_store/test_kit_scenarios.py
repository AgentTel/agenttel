"""Each kit scenario, read back from every store: the reads agree with the scenario's own facts.

    now ─────────▶ late_store_clock's, off the hour, with every store's clock a moment after it
    a budget ────▶ window_budget over the counts a store returned: has_data False is "No data"
"""

from __future__ import annotations

import dataclasses
from datetime import datetime

import pytest

from agenttel_server.data.storage import storage
from agenttel_server.models.slo import SloBudget, SloDefinition, SloType
from agenttel_server.models.telemetry_store import OperationKey, SliBucket, SliRank, SliSet
from agenttel_server.platform.slo.definition import sli_counts
from agenttel_server.platform.slo.measure import window_budget
from agenttel_server.platform.slo.reads import SloReading, bucket_burn, sli_points
from agenttel_server.platform.telemetry import sketch_aggregator as aggregator_module
from agenttel_server.platform.telemetry.derive import DerivePass
from agenttel_server.platform.telemetry.error_counters import error_counter_store
from agenttel_server.platform.telemetry.sketch_aggregator import (
    AGGREGATE_WINDOW_BUCKETS,
    SketchAggregator,
)
from agenttel_server.platform.telemetry_store.series import MINUTE
from tests.kit.scenarios import (
    REQUEST_COUNT,
    SCENARIOS,
    Scenario,
    client_only_keys,
    collector_down,
    late_store,
    quiet_route,
    sdk_defaults,
)
from tests.kit.stores import each_store, write  # noqa: F401 - each_store is a fixture
from tests.telemetry_store.test_contract import (  # noqa: F401 - fixtures: a store's clock, late
    late_store_clock,
    store_clock,
)

Window = tuple[datetime, datetime]


async def _window(store, scenario: Scenario, key: OperationKey, window: Window, *, all_spans: bool = False) -> SliBucket:
    found = await store.sli_window(scenario.tenant_id, [key], *window, all_spans=all_spans, now=scenario.now)
    return found[key]


def _slo(key: OperationKey) -> SloDefinition:
    return SloDefinition(
        id=f"slo-{key.service_name}", name="n", service_name=key.service_name, operation_name=key.operation_name,
        slo_type=SloType.AVAILABILITY, target=0.99, window_days=7,
    )


def _budget(key: OperationKey, bucket: SliBucket) -> SloBudget:
    """What a 99% availability SLO's budget says of the requests in this bucket."""
    counts = sli_counts(_slo(key), bucket)
    return window_budget(_slo(key), SloReading(slo_window=counts, current=counts))


def _reads_as_no_data(key: OperationKey, bucket: SliBucket) -> bool:
    budget = _budget(key, bucket)
    return (
        bucket.total == 0.0 and bucket.latency_p99_ms is None and bucket_burn(_slo(key), bucket) is None
        and not budget.has_data and budget.sli is None and budget.burn_rate is None
    )


async def _points(store, scenario: Scenario, key: OperationKey, window: Window) -> list[tuple[datetime, float | None]]:
    """The app's own request counts as stored, by minute: only the minutes that have one."""
    buckets = await store.metric_series(
        scenario.tenant_id, key.service_name, key.operation_name, REQUEST_COUNT, *window, MINUTE, now=scenario.now,
    )
    return [(bucket.start, bucket.avg) for bucket in buckets]


async def test_a_quiet_half_hour_is_no_data_not_no_errors(each_store, late_store_clock, isolated_test_tenant):  # noqa: F811
    scenario = quiet_route(late_store_clock, isolated_test_tenant)
    facts, key = scenario.facts, scenario.facts["key"]
    await write(each_store, scenario)

    busy = await _window(each_store, scenario, key, facts["busy"])
    quiet = await _window(each_store, scenario, key, facts["quiet"])

    assert (busy.total, busy.errors) == (facts["requests"], facts["bad"]) == (180.0, 1.0)
    budget = _budget(key, busy)
    assert budget.has_data and (budget.total, budget.bad) == (180.0, 1.0)
    assert _reads_as_no_data(key, quiet)
    assert len(await _points(each_store, scenario, key, facts["busy"])) == 30
    assert await _points(each_store, scenario, key, facts["quiet"]) == []


@pytest.fixture
def _counters_of_its_own():
    """The streaming counters hold this test's requests alone."""
    error_counter_store.clear()
    yield
    error_counter_store.clear()


async def test_a_running_total_beside_the_spans_isnt_the_request_rate(
    each_store, late_store_clock, isolated_test_tenant, monkeypatch, _counters_of_its_own,  # noqa: F811
):
    """The worker's passes, as they run on what arrived: the counters' last minutes, then the snapshot, then the page."""
    scenario = sdk_defaults(late_store_clock, isolated_test_tenant)
    facts, key = scenario.facts, scenario.facts["key"]
    await write(each_store, scenario)
    this_minute = int(scenario.now.timestamp() // 60)
    for span in scenario.spans:
        minute = int(span.end_time.timestamp() // 60)
        if minute >= this_minute - AGGREGATE_WINDOW_BUCKETS:
            error_counter_store.add(scenario.tenant_id, *key, minute, span.is_error)
    monkeypatch.setattr(aggregator_module, "current_minute_bucket", lambda: this_minute)

    await SketchAggregator()._aggregate_once()
    await DerivePass().derive_tenant(scenario.tenant_id)
    [row] = await storage.get_operations(key.service_name)

    assert (await _window(each_store, scenario, key, facts["whole"])).total == facts["requests"]
    # The total is there to be taken for the rate: 12,480 a minute, 208 a second.
    assert (await storage.get_metrics(*key))[REQUEST_COUNT] == facts["running_total"]
    assert row.name == key.operation_name
    assert row.throughput_rpm / 60 == pytest.approx(facts["a_second"])


async def test_calls_out_are_no_part_of_what_a_service_served(each_store, late_store_clock, isolated_test_tenant):  # noqa: F811
    scenario = client_only_keys(late_store_clock, isolated_test_tenant)
    facts, service, calls = scenario.facts, scenario.facts["service"], scenario.facts["client_key"]
    await write(each_store, scenario)

    served = await _window(each_store, scenario, service, facts["whole"])
    every_span = await _window(each_store, scenario, service, facts["whole"], all_spans=True)

    assert (served.sli_set, served.total, served.uncounted) == (SliSet.SERVED, facts["served"], facts["calls"])
    assert every_span.total == facts["served"] + facts["calls"]

    # The same by operation: in what the service served, the one that only calls out has no requests.
    by_operation = {}
    for all_spans in (False, True):
        breakdown = await each_store.sli_breakdown(
            scenario.tenant_id, service, *facts["whole"], MINUTE * 30, resolution=MINUTE, rank=SliRank(by="total"), from_range_start=True,
            all_spans=all_spans, now=scenario.now,
        )
        by_operation[all_spans] = {
            series.operation: sum(bucket.total for bucket in series.buckets) for series in breakdown.operations
        }
    assert by_operation[False].get(calls.operation_name, 0.0) == 0.0
    assert by_operation[True][calls.operation_name] == facts["calls"]


async def test_an_operation_that_only_calls_out_counts_its_calls(each_store, late_store_clock, isolated_test_tenant):  # noqa: F811
    """Asked for by itself it has no span that says it serves, so nothing is left out: not a route that went quiet."""
    scenario = client_only_keys(late_store_clock, isolated_test_tenant)
    facts, calls = scenario.facts, scenario.facts["client_key"]
    await write(each_store, scenario)

    own = await _window(each_store, scenario, calls, facts["whole"])
    every_span = await _window(each_store, scenario, calls, facts["whole"], all_spans=True)

    assert (own.sli_set, own.total, own.uncounted) == (SliSet.ALL, facts["calls"], 0.0)
    assert every_span.total == facts["calls"]


async def test_minutes_that_never_arrived_are_no_data(each_store, late_store_clock, isolated_test_tenant):  # noqa: F811
    scenario = collector_down(late_store_clock, isolated_test_tenant)
    facts, key = scenario.facts, scenario.facts["key"]
    down, back = facts["gap"]
    await write(each_store, scenario)

    inside = await _window(each_store, scenario, key, facts["inside_gap"])
    hour = await _window(each_store, scenario, key, facts["hour"])
    series = await each_store.sli_series(scenario.tenant_id, [key], *facts["hour"], MINUTE, now=scenario.now)

    assert _reads_as_no_data(key, inside)
    assert (hour.total, hour.errors) == (facts["arrived"], 0.0)
    minutes = series[key].buckets
    assert len(minutes) == 60
    assert all(
        _reads_as_no_data(key, minute) if down <= minute.start < back else minute.total == facts["a_minute"]
        for minute in minutes
    )
    arrived = [minute.start for minute in minutes if not down <= minute.start < back]
    history, *_ = await sli_points(scenario.tenant_id, _slo(key), *facts["hour"], MINUTE, scenario.now)
    assert [point["timestamp"] for point in history] == [start.isoformat() for start in arrived]
    assert await _points(each_store, scenario, key, facts["hour"]) == [(start, facts["a_minute"]) for start in arrived]


async def test_a_week_counts_the_same_on_a_store_whose_clock_is_late(each_store, late_store_clock, isolated_test_tenant):  # noqa: F811
    scenario = late_store(late_store_clock, isolated_test_tenant)
    facts, key = scenario.facts, scenario.facts["key"]
    await write(each_store, scenario)

    week = await _window(each_store, scenario, key, facts["week"])

    assert (week.total, week.errors) == (facts["requests"], facts["bad"]) == (13.0, 3.0)


@pytest.mark.parametrize("build", SCENARIOS, ids=lambda build: build.__name__)
def test_a_builder_gives_the_same_scenario_every_time(build, late_store_clock):  # noqa: F811
    first, again, elsewhere = (build(late_store_clock, tenant) for tenant in ("test_one", "test_one", "test_two"))

    assert first == again
    assert (first.now, first.tenant_id) == (late_store_clock, "test_one")
    assert len({span.span_id for scenario in (first, elsewhere) for span in scenario.spans}) == 2 * len(first.spans)
    assert all(span.end_time < first.now for span in first.spans)
    with pytest.raises(dataclasses.FrozenInstanceError):
        first.now = None
    with pytest.raises(TypeError):
        first.facts["key"] = None
