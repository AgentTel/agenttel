"""Live numbers reach the operation they were measured for, whatever its name and its service's name are.

    ingest process                         web process (ingests nothing)
    spans ─▶ counts, sketches ─▶ Redis ─▶ one pass: operations learned from the keys alone
                                             └─▶ computed_* ─▶ API, SLO agent

The keys used to hold plain names joined with ':', split again and used as scan patterns:
``GET /users/:id`` came back as ``GET /users/``, and ``GET /products/[id]`` matched nothing.
"""

from __future__ import annotations

import contextlib
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import pytest
from ddsketch import DDSketch
from httpx import AsyncClient
from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind

from agenttel_server.agents.slo import agent as slo_agent_module
from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.redis_client import redis_client
from agenttel_server.platform.telemetry import sketch_aggregator as agg_module
from agenttel_server.platform.telemetry.derive import derive_pass
from agenttel_server.platform.telemetry.error_counters import error_counter_store
from agenttel_server.platform.telemetry.sketch_aggregator import SketchAggregator
from agenttel_server.platform.telemetry.sketches import current_minute_bucket, sketch_store
from tests.integration.test_plain_otel_error_budget_e2e import PROTOBUF

# (service, operation), each a name a framework or a person gives
AWKWARD = [
    ("shop", "GET /users/:id"),
    ("shop", "GET /users/:id/orders"),
    ("shop", "GET /users/"),  # what the two above used to be read as
    ("shop", "GET /products/[id]"),
    ("shop", "GET /products/i"),  # what "[id]" matches as a pattern
    ("shop", "GET /files/*"),
    ("shop", "GET /files/a"),
    ("shop", "GET /find?"),
    ("shop", "GET /finds"),
    ("shop", "GET /win\\path"),
    ("shop", "  GET  /two spaces "),
    ("shop", "GET /größe/日本語/🛒"),
    ("shop", "GET /100%"),
    ("shop", "GET /users/%3Aid"),  # already looks encoded
    ("shop", "GET%20/users"),
    ("shop", "{id}^$|~.-_+&=#\"'\n\t"),
    ("shop", ":"),
    ("shop", "::"),
    ("cart:6379", "GET"),
    ("cart", "6379:GET"),  # the same text as the one above once joined with ':'
    ("[team]/*", "GET /"),
]
HALF_A_PAIR = ("shop", "cut off \ud83d")  # half an emoji, which plain UTF-8 can't encode


def _forget_local() -> None:
    error_counter_store.clear()
    sketch_store._sketches.clear()
    sketch_store._tenant_counts.clear()


@pytest.fixture(autouse=True)
def _clean_stores():
    _forget_local()
    yield
    _forget_local()


@pytest.fixture(autouse=True)
async def _redis():
    initialized_here = not redis_client.configured
    if initialized_here:
        await redis_client.initialize(settings.redis_url)
    for pattern in ("sketch*", "errcount*"):
        async for key in redis_client.client.scan_iter(match=pattern, count=200):
            await redis_client.client.delete(key)
    yield
    if initialized_here:
        with contextlib.suppress(Exception):
            await redis_client.close()
        redis_client._client = None


def _add(svc: str, op: str, total: int, errors: int = 0, ms: float = 100.0, bucket: int | None = None) -> None:
    bucket = current_minute_bucket() - 1 if bucket is None else bucket
    for i in range(total):
        error_counter_store.add(get_tenant_id(), svc, op, bucket, i < errors)
        sketch_store.add(get_tenant_id(), svc, op, bucket, ms)


async def _flush_as(monkeypatch, instance: str) -> None:
    """An ingest process's flush. Nothing stays in memory, so whoever reads next is another process."""
    with monkeypatch.context() as patch:
        patch.setattr(agg_module, "_instance_id", instance)
        await SketchAggregator()._flush_once()
    _forget_local()


@pytest.fixture
def written(monkeypatch) -> dict[tuple[str, str], dict[str, float]]:
    """What passes write to the operation metrics, kept here rather than in Postgres."""
    found: dict[tuple[str, str], dict[str, float]] = {}

    async def record(svc: str, op: str, metrics: dict[str, float]) -> None:
        found.setdefault((svc, op), {}).update(metrics)

    async def no_baselines(tuples) -> None:
        return None

    monkeypatch.setattr(storage, "record_metrics", record, raising=False)
    monkeypatch.setattr(SketchAggregator, "_write_all_baselines", lambda self, tuples: no_baselines(tuples))
    return found


# --- names ---------------------------------------------------------------------


@pytest.mark.parametrize("names", [AWKWARD, [*AWKWARD, HALF_A_PAIR]], ids=["awkward", "half a surrogate pair too"])
async def test_every_name_comes_back_from_redis_with_its_own_numbers(monkeypatch, written, names):
    """Two ingest processes, then a pass in a third that has seen none of the names. Each name has its own
    count, error rate and latency, so numbers landing on another name show."""
    sent = {}
    for instance in ("ingest-1", "ingest-2"):
        for i, (svc, op) in enumerate(names):
            _add(svc, op, total=10 + i, errors=1, ms=100.0 * (i + 1))
            sent[(svc, op)] = {"count": 2 * (10 + i), "errors": 2, "p99": 100.0 * (i + 1)}
        await _flush_as(monkeypatch, instance)

    await SketchAggregator()._aggregate_once()

    seen = {
        name: {
            "count": m["computed_span_count"],
            "errors": round(m.get("computed_error_rate", 0) * m["computed_span_count"], 6),
            "p99": pytest.approx(m["computed_latency_p99_ms"], rel=0.02),
        }
        for name, m in written.items()
    }
    assert seen == sent


async def test_keys_hold_names_as_parts_without_separators_or_glob_characters(monkeypatch):
    for svc, op in AWKWARD:
        _add(svc, op, total=1)
    await _flush_as(monkeypatch, "ingest-1")

    keys = [key for kind in ("sketch*", "errcount*") async for key in redis_client.client.scan_iter(match=kind)]
    assert len(keys) == 2 * len(AWKWARD)
    assert [k for k in keys if any(c in k for c in "*?[]\\ ")] == []
    assert {k.count(":") for k in keys if k.startswith("sketch")} == {5}
    assert {k.count(":") for k in keys if k.startswith("errcount")} == {4}


async def test_tenants_with_the_same_names_stay_apart(monkeypatch):
    """One tenant's count never reaches another's, ``a`` and ``a:b`` included."""
    tenant = get_tenant_id()
    bucket = current_minute_bucket() - 1
    for name, total in ((tenant, 5), (f"{tenant}:b", 7)):
        for _ in range(total):
            error_counter_store.add(name, "shop", "GET /users/:id", bucket, False)
    await _flush_as(monkeypatch, "ingest-1")
    await SketchAggregator()._aggregate_once()

    assert (await storage.get_metrics("shop", "GET /users/:id") or {}).get("computed_span_count") == 5


# --- ingest, aggregate, API, SLO agent --------------------------------------------


async def _send(client: AsyncClient, svc: str, op: str, total: int, at: datetime) -> None:
    """SERVER spans, encoded as the default OTLP/HTTP exporter sends them."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider(resource=Resource.create({"service.name": svc}))
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    end = int(at.timestamp() * 1e9)
    for _ in range(total):
        provider.get_tracer("app").start_span(
            op, kind=SpanKind.SERVER, start_time=end - 50_000_000,
            attributes={"http.request.method": "GET", "http.response.status_code": 200},
        ).end(end_time=end)
    response = await client.post(
        "/v1/traces", content=encode_spans(exporter.get_finished_spans()).SerializeToString(), headers=PROTOBUF,
    )
    assert response.status_code == 200, response.text


async def test_the_api_shows_live_numbers_and_the_agent_proposes(client: AsyncClient, monkeypatch):
    sent = {("shop", "GET /users/:id"): 1000, ("shop", "GET /products/[id]"): 1000, ("cart:6379", "GET"): 1000}
    a_minute_ago = datetime.now(timezone.utc) - timedelta(minutes=1)
    for (svc, op), total in sent.items():
        await _send(client, svc, op, total, a_minute_ago)
    await _flush_as(monkeypatch, "ingest-1")
    await SketchAggregator()._aggregate_once()
    await derive_pass.derive_tenant(get_tenant_id())

    live = {}
    for svc, op in sent:
        response = await client.get(f"/api/services/{quote(svc, safe='')}")
        assert response.status_code == 200, response.text
        rows = {row["name"]: row for row in response.json()["data"]["operations"]}
        assert rows[op]["throughput_rpm"] > 100, (svc, op, rows[op])  # 1,000 in a window of 5 to 6 minutes
        live[(svc, op)] = (await storage.get_metrics(svc, op))["computed_span_count"]
    assert live == sent

    def no_llm(scope):
        raise RuntimeError("no LLM in this test")

    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", no_llm)
    agent = SloAgent()
    reasoned = await agent.reason(await agent.observe())
    assert {(p["service"], p["operation"]) for p in reasoned["proposals"]} == set(sent)


# --- upgrades and failures ------------------------------------------------------


async def _old_version_flush(svc: str, op: str, total: int) -> None:
    """The keys a process of the version before wrote: plain names."""
    tenant, bucket, client = get_tenant_id(), current_minute_bucket() - 1, redis_client.client
    sketch = DDSketch(relative_accuracy=0.01)
    for _ in range(total):
        sketch.add(100.0)
    await client.set(f"sketch:{tenant}:{svc}:{op}:{bucket}:old-1", agg_module._serialize_sketch(sketch), ex=900)
    await client.hset(f"errcount:{tenant}:{svc}:{op}:{bucket}", mapping={"total": total, "errors": 0})


async def test_after_an_upgrade_old_keys_still_count_once(monkeypatch, written):
    """Old and new ingest processes side by side. A name the old keys can't carry is counted from the new
    process only, and isn't taken for another operation."""
    await _old_version_flush("shop", "GET /100%25", 30)
    await _old_version_flush("shop", "GET /products/[id]", 30)
    await _old_version_flush("shop", "GET /users/:id", 30)
    for op in ("GET /100%25", "GET /products/[id]", "GET /users/:id"):
        _add("shop", op, total=20)
    await _flush_as(monkeypatch, "new-1")

    await SketchAggregator()._aggregate_once()

    assert {name: m["computed_span_count"] for name, m in written.items()} == {
        ("shop", "GET /100%25"): 50, ("shop", "GET /products/[id]"): 50, ("shop", "GET /users/:id"): 20,
    }


async def test_a_process_of_the_old_version_sees_none_of_the_new_keys(monkeypatch):
    """It would take an encoded name for an operation, and write numbers under it that nothing cleans up."""
    _add("shop", "GET /cart", total=5)
    await _flush_as(monkeypatch, "new-1")
    old_patterns = ("sketch:*", "errcount:*")
    assert [key for p in old_patterns async for key in redis_client.client.scan_iter(match=p)] == []


async def test_a_redis_failure_counts_local_minutes_and_zeroes_nothing(monkeypatch, written):
    """Redis answers the SCANs and then fails. What's left is this process's own minutes; an operation
    it has none of keeps its last values: its requests weren't read, which isn't having had none."""
    _add("shop", "GET /elsewhere", total=40)
    _add("shop", "GET /here", total=40)
    await _flush_as(monkeypatch, "ingest-1")
    _add("shop", "GET /here", total=7)

    real_command, real_pipeline = redis_client.client.execute_command, redis_client.client.pipeline

    async def only_scan(*args, **kwargs):
        if args[0] != "SCAN":
            raise ConnectionError("redis went away")
        return await real_command(*args, **kwargs)

    def failing_pipeline(*args, **kwargs):
        pipe = real_pipeline(*args, **kwargs)

        async def execute(*a, **kw):
            raise ConnectionError("redis went away")

        pipe.execute = execute
        return pipe

    monkeypatch.setattr(redis_client.client, "execute_command", only_scan)
    monkeypatch.setattr(redis_client.client, "pipeline", failing_pipeline)
    await SketchAggregator()._aggregate_once()

    assert {name: m["computed_span_count"] for name, m in written.items()} == {("shop", "GET /here"): 7}


async def _other_accuracy(client, key: str) -> None:
    sketch = DDSketch(relative_accuracy=0.05)
    sketch.add(100.0)
    await client.set(key, agg_module._serialize_sketch(sketch))


UNREADABLE = {
    "counter: text, not a hash": ("errcount2", lambda client, key: client.set(key, "x")),
    "counter: a total that isn't a number": ("errcount2", lambda client, key: client.hset(key, "total", "x")),
    "counter: a total that isn't text": ("errcount2", lambda client, key: client.hset(key, "total", b"\xff")),
    "sketch: a hash": ("sketch2", lambda client, key: client.hset(key, "a", "b")),
    "sketch: text": ("sketch2", lambda client, key: client.set(key, "x")),
    "sketch: raw bytes": ("sketch2", lambda client, key: client.set(key, b"\xff\x80")),
    "sketch: another accuracy": ("sketch2", _other_accuracy),
}


@pytest.mark.parametrize("kind, spoil", UNREADABLE.values(), ids=UNREADABLE.keys())
async def test_a_key_that_cant_be_read_costs_no_other_operation(monkeypatch, written, kind, spoil):
    """Nor is the operation it belongs to written as having had no requests: they weren't read."""
    minute = current_minute_bucket() - 1  # read once: a minute passing would make the one before it this one
    for op in ("GET /fine", "GET /spoiled"):
        _add("shop", op, total=6, bucket=minute)
    await _flush_as(monkeypatch, "ingest-1")
    client = redis_client.client
    (key,) = [k async for k in client.scan_iter(match=f"{kind}:*spoiled*")]
    await client.delete(key)
    await spoil(client, key)

    await SketchAggregator()._aggregate_once()

    count, p99 = "computed_span_count", "computed_latency_p99_ms"
    fine, spoiled = written[("shop", "GET /fine")], written[("shop", "GET /spoiled")]
    assert (fine[count], fine[p99]) == (6, pytest.approx(100, rel=0.02))
    if kind == "errcount2":
        assert (spoiled.get(count), spoiled[p99]) == (None, pytest.approx(100, rel=0.02))
    else:
        assert (spoiled[count], spoiled.get(p99)) == (6, None)

    _add("shop", "GET /spoiled", total=4, bucket=minute - 1)  # a minute that can be read
    await _flush_as(monkeypatch, "ingest-1")
    await SketchAggregator()._aggregate_once()
    assert written[("shop", "GET /spoiled")][count] == (4 if kind == "errcount2" else 10)
    assert written[("shop", "GET /spoiled")][p99] == pytest.approx(100, rel=0.02)


async def test_a_counter_that_cant_be_written_adds_no_other_twice():
    """Both minutes go to Redis in one round trip. Putting both back when one fails sent the other again."""
    bucket = current_minute_bucket() - 1
    key = f"errcount2:{get_tenant_id()}:shop:%s:{bucket}"
    await redis_client.client.set(key % "bad", "x")
    for op in ("bad", "fine"):
        _add("shop", op, total=6, bucket=bucket)
    flusher = SketchAggregator()
    await flusher._flush_once()
    await flusher._flush_once()

    assert await redis_client.client.hget(key % "fine", "total") == "6"
    kept = error_counter_store.counts_by_operation(bucket)
    assert {op: total for (_, _, op), (total, _) in kept.items()} == {"bad": 6}  # for the next flush


# --- cost -----------------------------------------------------------------------


async def test_a_pass_scans_once_however_many_operations_there_are(monkeypatch, written):
    """A scan per operation made a pass grow with the square of the operations: 500 took longer than the
    15 s between passes."""
    for i in range(120):
        for back in (1, 2):
            _add("shop", f"GET /r{i}/:id", total=1, bucket=current_minute_bucket() - back)
    await _flush_as(monkeypatch, "ingest-1")

    scans, reads = [], []
    client = redis_client.client
    real_scan, real_command, real_pipeline = client.scan_iter, client.execute_command, client.pipeline

    def scan_iter(*args, **kwargs):
        scans.append(kwargs)
        return real_scan(*args, **kwargs)

    async def execute_command(*args, **kwargs):
        if args[0] != "SCAN":
            reads.append(args[0])
        return await real_command(*args, **kwargs)

    def pipeline(*args, **kwargs):
        reads.append("pipeline")
        return real_pipeline(*args, **kwargs)

    monkeypatch.setattr(client, "scan_iter", scan_iter)
    monkeypatch.setattr(client, "execute_command", execute_command)
    monkeypatch.setattr(client, "pipeline", pipeline)
    await SketchAggregator()._aggregate_once()

    assert len(scans) == 2  # the sketches, the counters
    assert len(reads) <= 10  # 240 keys of each kind, 50 at a time
    assert len(written) == 120
    assert {m["computed_span_count"] for m in written.values()} == {2}
