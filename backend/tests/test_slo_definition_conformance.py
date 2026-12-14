"""Every kind of SLO counts its bad requests, and the same maths follows.

One line per kind in KINDS: an SLO, and how N bad of M requests look in its bucket. Adding a kind
fails ``test_every_kind_has_a_line`` until it has one, and every rule here then runs on it.

    bucket ──▶ sli_counts(slo, bucket) ──▶ windows.py at slo.objective ── same answer per kind

``test_every_kind_measures_the_same`` goes through the whole of measurement, ``_measured``; what
a real store's reads do is in test_slo_latency_paths.py.
"""

from __future__ import annotations

import math
import random
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agenttel_server.models.slo import (
    SloDefinition,
    SloProposal,
    SloType,
    format_objective,
    format_threshold,
    slo_bad_noun,
    slo_objective,
    slo_statement,
    slo_threshold_ms,
)
from agenttel_server.models.telemetry_store import OperationKey, SliBucket, SpanRecord
from agenttel_server.platform.benchmarks import BURN_RATE_ALERT_WINDOWS, SLO_RULES
from agenttel_server.platform.slo.definition import (
    SloDefinitionError,
    bad_spans,
    check_definition,
    drill_defaults,
    needs_latency,
    sli_counts,
    slow_bands,
    with_definition,
)
from agenttel_server.platform.slo.measure import ALERT_WINDOWS, _measured
from agenttel_server.platform.slo.reads import SloReading
from agenttel_server.platform.slo.status import slice_status
from agenttel_server.platform.slo.windows import (
    Counts,
    WindowWalk,
    alert_windows,
    bad_ratio,
    budget_minutes_remaining,
    budget_remaining,
    burn_alerts,
    burn_rate,
    burn_rows,
    enough_bad,
    may_fire_early,
    without,
)
from agenttel_server.platform.slo.zones import DEFAULT_LINES
from agenttel_server.platform.telemetry_store import histogram
from agenttel_server.platform.telemetry_store.histogram import bucket_index
from tests.sli_traffic import OPERATION, SERVICE, write_traffic

NOW = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
OBJECTIVE = 0.99
TABLE = alert_windows(BURN_RATE_ALERT_WINDOWS)


def _slo(slo_type: SloType, target: float, **fields: object) -> SloDefinition:
    return SloDefinition(
        id="s", name="n", service_name=SERVICE, operation_name=OPERATION, slo_type=slo_type, target=target, **fields,
    )


def _failed(total: float, bad: float) -> SliBucket:
    return SliBucket(start=NOW, total=total, errors=bad, latency_p99_ms=None)


def _slow_against(threshold_ms: float) -> Callable[[float, float], SliBucket]:
    """N slow of M: none of them failed, so a site reading real errors gets a different answer."""
    limit = bucket_index(threshold_ms)

    def bucket(total: float, bad: float) -> SliBucket:
        latency = {limit: total - bad, limit + 1: bad}
        return SliBucket(start=NOW, total=total, errors=0.0, latency_p99_ms=None, latency=latency)

    return bucket


@dataclass(frozen=True)
class Kind:
    id: str
    slo: SloDefinition
    bucket: Callable[[float, float], SliBucket]


KINDS = [
    Kind("availability", _slo(SloType.AVAILABILITY, OBJECTIVE), _failed),
    Kind("latency", _slo(SloType.LATENCY, 300.0, latency_objective=OBJECTIVE), _slow_against(300.0)),
    # Under 1 ms: burn_rate(x, slo.target) would give a number rather than None, the quiet way to go wrong.
    Kind("latency-sub-ms", _slo(SloType.LATENCY, 0.33, latency_objective=OBJECTIVE), _slow_against(0.33)),
]
each_kind = pytest.mark.parametrize("kind", KINDS, ids=[k.id for k in KINDS])


def test_every_kind_has_a_line():
    assert {kind.slo.slo_type for kind in KINDS} == set(SloType)


@each_kind
def test_a_kinds_bucket_counts_its_bad_requests(kind):
    assert sli_counts(kind.slo, kind.bucket(1000.0, 7.0)) == Counts(1000.0, 7.0)
    assert sli_counts(kind.slo, kind.bucket(0.0, 0.0)) == Counts(0.0, 0.0)
    assert kind.slo.objective == OBJECTIVE


@each_kind
@pytest.mark.parametrize(("total", "bad"), [(1000.0, 0.0), (1000.0, 7.0), (1000.0, 10.0), (1000.0, 30.0), (10_000.0, 2_500.0)])
def test_every_kind_has_the_same_budget_burn_and_status(kind, total, bad):
    counts = sli_counts(kind.slo, kind.bucket(total, bad))
    plain = Counts(total, bad)
    objective = kind.slo.objective

    assert bad_ratio(counts) == bad_ratio(plain)
    assert burn_rate(counts, objective) == pytest.approx(bad / total / (1 - OBJECTIVE))
    left = budget_remaining(counts, objective)
    assert left == budget_remaining(plain, OBJECTIVE)
    assert budget_minutes_remaining(left, objective, 30) == budget_minutes_remaining(
        budget_remaining(plain, OBJECTIVE), OBJECTIVE, 30,
    )
    assert slice_status(counts, objective) == slice_status(plain, OBJECTIVE)
    assert WindowWalk(counts, [counts], objective).hours_left(3.0, 10.0) == WindowWalk(plain, [plain], OBJECTIVE).hours_left(3.0, 10.0)


@each_kind
def test_every_kind_fires_the_same_rows(kind):
    def by_window(total: float, bad: float) -> dict[timedelta, Counts]:
        return {window: sli_counts(kind.slo, kind.bucket(total, bad)) for row in TABLE for window in (row.long, row.short)}

    def plain(total: float, bad: float) -> dict[timedelta, Counts]:
        return {window: Counts(total, bad) for row in TABLE for window in (row.long, row.short)}

    # 20x on all rows; one bad request, which is too few; and nothing wrong.
    for total, bad in ((1000.0, 200.0), (100.0, 1.0), (1000.0, 0.0)):
        assert burn_rows(by_window(total, bad), kind.slo.objective, TABLE) == burn_rows(plain(total, bad), OBJECTIVE, TABLE)
        assert burn_alerts(by_window(total, bad), kind.slo.objective, TABLE) == burn_alerts(plain(total, bad), OBJECTIVE, TABLE)
    assert burn_alerts(by_window(1000.0, 200.0), kind.slo.objective, TABLE)
    assert not burn_alerts(by_window(100.0, 1.0), kind.slo.objective, TABLE)

    fastest = TABLE[0]
    counts = sli_counts(kind.slo, kind.bucket(1000.0, 1000.0))
    assert may_fire_early(fastest, counts, kind.slo.objective, timedelta(minutes=20)) is True


def _reading(kind: Kind, total: float, bad: float) -> SloReading:
    """What a store's read gives this kind: the window, the last hour and each alert window."""
    counts = sli_counts(kind.slo, kind.bucket(total, bad))
    windows = {window: counts for row in ALERT_WINDOWS for window in (row.long, row.short)}
    return SloReading(
        slo_window=counts, current=counts, by_window=windows,
        window_starts={window: NOW - window for window in windows}, first_request=NOW - timedelta(days=5),
    )


MEASURED = ("budget_remaining", "burn_rate", "budget_minutes_remaining", "sli", "bad", "total", "allowed_bad",
            "exhaustion_hours", "low_traffic", "status", "status_reason", "firing_alert", "burn_windows", "has_data")


@each_kind
@pytest.mark.parametrize(("total", "bad"), [
    (0.0, 0.0),  # no data
    (100_000.0, 0.0),
    (100_000.0, 500.0),  # 0.5x: half left, and it never runs out
    (100_000.0, 900.0),  # 0.9x: under the low-budget line
    (100_000.0, 1100.0),  # spent, no row fires
    (100_000.0, 20_000.0),  # 20x: every row
    (150.0, 2.0),  # spent by too few: low traffic
])
def test_every_kind_measures_the_same(kind, total, bad):
    """N bad of M requests at objective o: the same budget, burn, table, alerts and status."""
    reference = _measured(KINDS[0].slo, _reading(KINDS[0], total, bad), NOW - timedelta(days=60), None, NOW, DEFAULT_LINES)
    measured = _measured(kind.slo, _reading(kind, total, bad), NOW - timedelta(days=60), None, NOW, DEFAULT_LINES)
    assert {f: getattr(measured.budget, f) for f in MEASURED} == {f: getattr(reference.budget, f) for f in MEASURED}
    assert measured.alerts == reference.alerts


@each_kind
def test_a_spent_budget_on_too_few_requests_reads_at_risk_for_every_kind(kind):
    budget = _measured(kind.slo, _reading(kind, 150.0, 2.0), NOW - timedelta(days=60), None, NOW, DEFAULT_LINES).budget
    assert budget.budget_remaining == 0.0
    assert (budget.status, budget.status_reason, budget.low_traffic, budget.drives_zones) == ("at_risk", "low_traffic", True, False)
    assert budget.allowed_bad == 1.5


@each_kind
def test_it_runs_out_only_over_a_burn_of_one_for_every_kind(kind):
    def hours(total: float, bad: float, reading: SloReading | None = None) -> float | None:
        reading = reading or _reading(kind, total, bad)
        return _measured(kind.slo, reading, NOW - timedelta(days=60), None, NOW, DEFAULT_LINES).budget.exhaustion_hours

    assert hours(100_000.0, 900.0) is None  # no burn row firing
    assert hours(100_000.0, 1000.0) == 0.0  # spent, whatever the burn
    assert hours(100_000.0, 20_000.0) == 0.0
    # A nearly empty budget, and a last hour just over 1, with no row firing: it isn't running out.
    near = _reading(kind, 100_000.0, 990.0)
    near.current = sli_counts(kind.slo, kind.bucket(1000.0, 11.0))
    assert hours(0, 0, near) is None


@pytest.mark.parametrize(("objective", "rows"), [
    (0.99, [True, True, True, True]),
    (0.95, [True, True, True, True]),
    (0.9306, [True, True, True, True]),  # just over 1 - 1/14.4
    (0.93, [False, True, True, True]),
    (0.9, [False, True, True, True]),
])
def test_can_fire_says_which_rows_this_objective_can_reach(objective, rows):
    slo = _slo(SloType.LATENCY, 300.0, latency_objective=objective)
    kind = Kind("latency", slo, _slow_against(300.0))
    budget = _measured(slo, _reading(kind, 1000.0, 1000.0), NOW - timedelta(days=60), None, NOW, DEFAULT_LINES).budget
    assert [row.can_fire for row in budget.burn_windows] == rows
    # A row that can't fire doesn't: a full outage at 90% burns at 10x, under 14.4x.
    assert all(row.can_fire or not row.firing for row in budget.burn_windows)


@each_kind
def test_a_correction_takes_out_its_bad_requests_for_every_kind(kind):
    whole = sli_counts(kind.slo, kind.bucket(1000.0, 30.0))
    inside = sli_counts(kind.slo, kind.bucket(100.0, 25.0))
    assert without(whole, [inside]) == Counts(900.0, 5.0)


@each_kind
def test_a_definition_survives_a_dump(kind):
    dump = kind.slo.model_dump()
    assert {"objective", "threshold_ms", "statement", "bad_noun"} <= dump.keys()
    assert SloDefinition(**dump) == kind.slo
    assert SloDefinition(**dump).model_dump() == dump


@each_kind
def test_with_definition_writes_the_objective_where_this_kind_holds_it(kind):
    edited = with_definition(kind.slo, objective=0.95)
    assert edited.objective == 0.95
    assert kind.slo.objective == OBJECTIVE  # a copy
    # What with_definition is for: model_copy ignores a computed field without saying so.
    assert kind.slo.model_copy(update={"objective": 0.95}).objective == OBJECTIVE


@each_kind
def test_a_kinds_own_definition_passes_and_its_type_is_checked(kind):
    check_definition(kind.slo.slo_type, kind.slo.target)
    check_definition(kind.slo.slo_type, kind.slo.target, window_days=30, new=True, operation_name=OPERATION)
    for bad_window in (0, 14, 365):
        with pytest.raises(SloDefinitionError):
            check_definition(kind.slo.slo_type, kind.slo.target, window_days=bad_window)
    for not_a_number in (float("nan"), float("inf")):
        with pytest.raises(SloDefinitionError):
            check_definition(kind.slo.slo_type, not_a_number)


@pytest.mark.parametrize("call", [
    lambda: sli_counts(SimpleNamespace(id="s", slo_type="freshness", target=1.0), _failed(1.0, 0.0)),
    lambda: needs_latency([SimpleNamespace(slo_type="freshness")]),
    lambda: check_definition("freshness", 0.99),
    lambda: with_definition(SimpleNamespace(slo_type="freshness"), objective=0.9),
    lambda: slo_objective("freshness", 0.99, 0.99),
    lambda: slo_threshold_ms("freshness", 0.99),
    lambda: slo_statement("freshness", 0.99, 0.99),
    lambda: slo_bad_noun("freshness"),
    lambda: SloDefinition.model_construct(slo_type="freshness", target=0.99, latency_objective=0.99).objective,
    lambda: SloDefinition.model_construct(slo_type="freshness", target=0.99, latency_objective=0.99).statement,
    lambda: bad_spans(SimpleNamespace(slo_type="freshness")),
    lambda: drill_defaults(SimpleNamespace(slo_type="freshness")),
    lambda: slow_bands(SimpleNamespace(slo_type="freshness"), {}),
], ids=[
    "sli_counts", "needs_latency", "check_definition", "with_definition",
    "objective", "threshold", "statement", "bad_noun", "model-objective", "model-statement",
    "bad_spans", "drill_defaults", "slow_bands",
])
def test_an_unknown_kind_raises_everywhere(call):
    with pytest.raises(ValueError, match="freshness"):
        call()


# --- A missed site fails loudly ---------------------------------------------------------------------


@pytest.mark.parametrize("call", [
    lambda bucket: bad_ratio(bucket),
    lambda bucket: burn_rate(bucket, OBJECTIVE),
    lambda bucket: budget_remaining(bucket, OBJECTIVE),
    lambda bucket: slice_status(bucket, OBJECTIVE),
    lambda bucket: without(bucket, []),
    lambda bucket: enough_bad(bucket, bucket),
    lambda bucket: may_fire_early(TABLE[0], bucket, OBJECTIVE, timedelta(minutes=20)),
], ids=["bad_ratio", "burn_rate", "budget_remaining", "slice_status", "without", "enough_bad", "may_fire_early"])
def test_an_sli_bucket_passed_straight_in_raises(call):
    with pytest.raises(AttributeError):
        call(SliBucket(start=NOW, total=1000.0, errors=1.0, latency_p99_ms=None))


def test_a_latency_bucket_read_without_its_histogram_raises():
    slo = _slo(SloType.LATENCY, 300.0)
    with pytest.raises(RuntimeError, match="with_latency"):
        sli_counts(slo, SliBucket(start=NOW, total=10.0, errors=0.0, latency_p99_ms=None))
    # Nothing was requested, so nothing is being read as "no slow requests".
    assert sli_counts(slo, SliBucket(start=NOW, total=0.0, errors=0.0, latency_p99_ms=None)) == Counts(0.0, 0.0)
    assert sli_counts(slo, SliBucket(start=NOW, total=0.0, errors=0.0, latency_p99_ms=None, latency={})) == Counts(0.0, 0.0)


@pytest.mark.parametrize("target", [float("nan"), float("inf"), 0.0, -5.0])
def test_a_saved_threshold_with_nothing_to_measure_reads_as_no_data(target):
    bucket = SliBucket(start=NOW, total=10.0, errors=0.0, latency_p99_ms=None, latency={bucket_index(100.0): 10.0})
    assert sli_counts(_slo(SloType.LATENCY, target), bucket) == Counts(0.0, 0.0)


def test_the_bucket_holding_the_threshold_counts_as_under_it():
    latency = {bucket_index(300.0) - 1: 1.0, bucket_index(300.0): 2.0, bucket_index(300.0) + 1: 4.0}
    bucket = SliBucket(start=NOW, total=7.0, errors=7.0, latency_p99_ms=None, latency=latency)
    assert sli_counts(_slo(SloType.LATENCY, 300.0), bucket) == Counts(7.0, 4.0)  # and failures don't come into it


def _span(duration_ms: float, *, error: bool, weight: float) -> SpanRecord:
    return SpanRecord(
        trace_id="t", span_id="s", service_name=SERVICE, operation_name=OPERATION,
        start_time=NOW - timedelta(milliseconds=duration_ms), end_time=NOW, duration_ms=duration_ms,
        status_code=2 if error else 1, is_error=error, sample_weight=weight,
    )


@each_kind
@pytest.mark.parametrize("seed", [1, 2, 3])
def test_a_kinds_bad_spans_weigh_its_bad_count(kind, seed):
    """A drill-down lists what the bar counts: the spans bad_spans picks weigh the bad that sli_counts
    finds in the bucket a store builds from the same spans."""
    rng = random.Random(seed)
    middle = kind.slo.threshold_ms or 100.0
    top = histogram.bucket_upper(bucket_index(middle))
    durations = [rng.lognormvariate(math.log(middle), 1.0) for _ in range(2000)]
    durations += [middle, top, top * (1 + 1e-12), 2.0 ** round(math.log2(middle)), 0.0]
    spans = [_span(d, error=rng.random() < 0.1, weight=rng.choice([1.0, 0.1, 2.5, 0.0])) for d in durations]
    latency: dict[int, float] = {}
    for span in spans:
        histogram.add(latency, span.duration_ms, span.sample_weight)
    bucket = SliBucket(
        start=NOW, total=sum(span.sample_weight for span in spans),
        errors=sum(span.sample_weight for span in spans if span.is_error), latency_p99_ms=None, latency=latency,
    )

    bad = bad_spans(kind.slo)
    counted = sli_counts(kind.slo, bucket).bad
    assert counted > 0
    assert sum(span.sample_weight for span in spans if bad.is_bad(span)) == pytest.approx(counted)


async def test_counts_from_a_store_read_with_and_without_histograms(memory_telemetry_store):
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=95, latency_ms=100.0, tenant_id="t")
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=5, errors=5, latency_ms=900.0, tenant_id="t")
    key = OperationKey(SERVICE, OPERATION)
    end = datetime.now(timezone.utc) + timedelta(minutes=1)
    start = end - timedelta(hours=1)

    bucket = (await memory_telemetry_store.sli_window("t", [key], start, end, with_latency=True))[key]
    assert sli_counts(_slo(SloType.LATENCY, 300.0), bucket) == Counts(100.0, 5.0)
    assert sli_counts(_slo(SloType.LATENCY, 1000.0), bucket) == Counts(100.0, 0.0)
    assert sli_counts(_slo(SloType.AVAILABILITY, 0.99), bucket) == Counts(100.0, 5.0)

    unasked = (await memory_telemetry_store.sli_window("t", [key], start, end))[key]
    with pytest.raises(RuntimeError):
        sli_counts(_slo(SloType.LATENCY, 300.0), unasked)
    assert sli_counts(_slo(SloType.AVAILABILITY, 0.99), unasked) == Counts(100.0, 5.0)


def test_needs_latency_asks_when_any_slo_in_the_read_is_latency():
    availability, latency = _slo(SloType.AVAILABILITY, 0.99), _slo(SloType.LATENCY, 300.0)
    assert needs_latency([availability, latency]) is True
    assert needs_latency([availability]) is False
    assert needs_latency([]) is False


# --- The computed fields ----------------------------------------------------------------------------


@pytest.mark.parametrize(("slo", "objective", "threshold", "statement", "noun"), [
    (_slo(SloType.AVAILABILITY, 0.999), 0.999, None, "99.9% availability", "failed requests"),
    (_slo(SloType.AVAILABILITY, 0.99), 0.99, None, "99% availability", "failed requests"),
    (_slo(SloType.AVAILABILITY, 0.99999), 0.99999, None, "99.999% availability", "failed requests"),
    (_slo(SloType.LATENCY, 300.0), 0.99, 300.0, "99% of requests under 300 ms", "slow requests"),
    (_slo(SloType.LATENCY, 725.0, latency_objective=0.999), 0.999, 725.0, "99.9% of requests under 725 ms", "slow requests"),
    (_slo(SloType.LATENCY, 0.33, latency_objective=0.95), 0.95, 0.33, "95% of requests under 0.33 ms", "slow requests"),
    (_slo(SloType.LATENCY, 1.27), 0.99, 1.27, "99% of requests under 1.27 ms", "slow requests"),
    (_slo(SloType.LATENCY, 12.5), 0.99, 12.5, "99% of requests under 12.5 ms", "slow requests"),
    (_slo(SloType.LATENCY, 0.003), 0.99, 0.003, "99% of requests under 0.003 ms", "slow requests"),
], ids=lambda value: value.statement if isinstance(value, SloDefinition) else None)
def test_what_an_slo_says_it_promises(slo, objective, threshold, statement, noun):
    assert (slo.objective, slo.threshold_ms, slo.statement, slo.bad_noun) == (objective, threshold, statement, noun)


@pytest.mark.parametrize(("slo", "short"), [
    (_slo(SloType.AVAILABILITY, 0.999), "99.9%"),
    (_slo(SloType.AVAILABILITY, 0.99999), "99.999%"),
    (_slo(SloType.LATENCY, 725.0), "99% under 725 ms"),
    (_slo(SloType.LATENCY, 1.27, latency_objective=0.999), "99.9% under 1.27 ms"),
    (_slo(SloType.LATENCY, float("nan")), "Unreadable target"),
    (_slo(SloType.AVAILABILITY, float("inf")), "Unreadable target"),
], ids=lambda value: value if isinstance(value, str) else None)
def test_the_short_form_of_the_promise(slo, short):
    assert slo.statement_short == short
    assert slo.model_dump()["statement_short"] == short


@pytest.mark.parametrize(("ms", "text"), [
    (300.0, "300 ms"), (1000.0, "1000 ms"), (1.27, "1.27 ms"), (0.33, "0.33 ms"), (0.003, "0.003 ms"), (12.5, "12.5 ms"),
    (0.001, "0.001 ms"), (1.2345, "1.234 ms"), (0.0004, "<0.001 ms"), (0.0, "0 ms"),
])
def test_a_threshold_reads_as_it_was_saved(ms, text):
    assert format_threshold(ms) == text


@pytest.mark.parametrize(("fraction", "text"), [
    (0.9, "90%"), (0.95, "95%"), (0.99, "99%"), (0.995, "99.5%"), (0.999, "99.9%"), (0.9995, "99.95%"),
    (0.9999, "99.99%"), (0.99999, "99.999%"), (0.97854, "97.854%"), (0.07, "7%"),
])
def test_an_objective_reads_with_the_digits_it_has(fraction, text):
    assert format_objective(fraction) == text


@pytest.mark.parametrize(("slo_type", "target"), [
    (SloType.AVAILABILITY, float("nan")), (SloType.AVAILABILITY, float("inf")),
    (SloType.LATENCY, float("nan")), (SloType.LATENCY, float("inf")),
])
def test_a_saved_target_that_isnt_a_number_stays_out_of_the_sentence(slo_type, target):
    slo = _slo(slo_type, target)
    assert slo.statement == slo.statement_short == "Unreadable target"
    assert "nan" not in slo.model_dump()["statement"]


def test_the_computed_fields_follow_an_edit_of_the_saved_fields():
    latency = _slo(SloType.LATENCY, 300.0)
    latency.target = 450.0
    latency.latency_objective = 0.95
    assert (latency.objective, latency.threshold_ms, latency.statement) == (0.95, 450.0, "95% of requests under 450 ms")

    availability = _slo(SloType.AVAILABILITY, 0.999)
    availability.target = 0.995
    assert (availability.objective, availability.statement) == (0.995, "99.5% availability")
    assert availability.model_copy(update={"target": 0.99}).objective == 0.99


def test_the_default_objective_is_the_one_rule_serves():
    assert _slo(SloType.LATENCY, 300.0).latency_objective == SLO_RULES["latency_objective"]["default"] == 0.99


def test_with_definition_per_kind():
    latency = _slo(SloType.LATENCY, 300.0)
    edited = with_definition(latency, 450.0, 0.95)
    assert (edited.target, edited.latency_objective, edited.objective) == (450.0, 0.95, 0.95)
    assert with_definition(latency, target=450.0).latency_objective == latency.latency_objective
    assert with_definition(latency, objective=0.95).target == latency.target
    assert with_definition(latency) == latency

    availability = _slo(SloType.AVAILABILITY, 0.999)
    assert with_definition(availability, 0.995).target == 0.995
    assert with_definition(availability, objective=0.995).target == 0.995
    assert with_definition(availability, 0.995, 0.995).latency_objective == availability.latency_objective
    with pytest.raises(ValueError, match="objective"):
        with_definition(availability, 0.995, 0.99)


@pytest.mark.parametrize(("slo_type", "target", "objective", "threshold", "statement", "noun"), [
    (SloType.AVAILABILITY, 0.999, 0.999, None, "99.9% availability", "failed requests"),
    (SloType.LATENCY, 250.0, 0.99, 250.0, "99% of requests under 250 ms", "slow requests"),
])
def test_a_proposal_says_what_its_accept_would_promise(slo_type, target, objective, threshold, statement, noun):
    proposal = SloProposal(
        id="p", agent_id="slo-agent", service_name=SERVICE, operation_name=OPERATION, slo_type=slo_type,
        proposed_target=target, reasoning="r", observed_baseline=0.5, headroom_pct=10.0,
    )
    assert (proposal.objective, proposal.threshold_ms, proposal.statement, proposal.bad_noun) == (
        objective, threshold, statement, noun,
    )
    dump = proposal.model_dump()
    assert SloProposal(**dump) == proposal
    assert SloProposal.model_validate({**dump, "proposed_target": target * 0.95}).proposed_target == target * 0.95


# --- What an SLO can be set to ----------------------------------------------------------------------


@pytest.mark.parametrize("target", [0.9, 0.95, 0.999, 0.9999, 0.99999])
def test_availability_targets_in_range(target):
    check_definition(SloType.AVAILABILITY, target)


@pytest.mark.parametrize("target", [0.0, 0.5, 0.8999, 0.999991, 1.0, 99.9, -0.5, math.nan])
def test_availability_targets_out_of_range(target):
    with pytest.raises(SloDefinitionError, match="."):
        check_definition(SloType.AVAILABILITY, target)


def test_an_availability_slo_has_no_objective_of_its_own():
    with pytest.raises(SloDefinitionError, match="objective"):
        check_definition(SloType.AVAILABILITY, 0.999, objective=0.99)


@pytest.mark.parametrize("target", [0.001, 0.33, 300.0, 60_000.0])
def test_latency_thresholds_in_range(target):
    check_definition(SloType.LATENCY, target)


@pytest.mark.parametrize("target", [0.0009, 0.0, -5.0, 1e-320, math.nan, math.inf])
def test_latency_thresholds_out_of_range(target):
    with pytest.raises(SloDefinitionError):
        check_definition(SloType.LATENCY, target)


@pytest.mark.parametrize("objective", [0.9, 0.93, 0.99, 0.995, 0.999])
def test_latency_objectives_in_range(objective):
    check_definition(SloType.LATENCY, 300.0, objective=objective)


@pytest.mark.parametrize("objective", [0.0, 0.5, 0.8999, 0.9991, 0.9999, 1.0, 99.0, math.nan, math.inf])
def test_latency_objectives_out_of_range(objective):
    with pytest.raises(SloDefinitionError, match="objective"):
        check_definition(SloType.LATENCY, 300.0, objective=objective)


@pytest.mark.parametrize("operation", [None, "", "   ", "\t"])
def test_a_new_latency_slo_needs_an_operation(operation):
    with pytest.raises(SloDefinitionError, match="operation"):
        check_definition(SloType.LATENCY, 300.0, new=True, operation_name=operation)
    # A saved one stays as it is, and a new availability SLO can cover a whole service.
    check_definition(SloType.LATENCY, 300.0)
    check_definition(SloType.AVAILABILITY, 0.999, new=True, operation_name=operation)


def test_the_rules_as_served():
    assert SLO_RULES == {
        "window_days": [7, 28, 30, 90],
        "availability_target": {"min": 0.9, "max": 0.99999},
        "latency_threshold_min_ms": 0.001,
        "latency_objective": {"min": 0.9, "max": 0.999, "default": 0.99},
    }
