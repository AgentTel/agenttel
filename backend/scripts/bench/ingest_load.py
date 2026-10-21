"""Steady OTLP load against an ingest endpoint, for the go/no-go ingest criterion (spec §10, #5).

    python scripts/bench/ingest_load.py --url http://127.0.0.1:4318 --key at_... \\
        --rate 2000 --duration 600 --out report.json

Sends OTLP/HTTP protobuf, ``--batch`` spans per request (512, as an SDK's batch processor
does), at ``--rate`` spans per second, like an exporter:

    every batch/rate seconds ──▶ new batch (unique trace and span ids, timestamps now)
                                 ──▶ POST /v1/traces, at most --concurrency in flight
                                       503 / 429 ──▶ wait Retry-After, resend the same batch
                                                     (same ids, so ingest's dedup token matches)

The report has the requests by status, request latency p50/p99 (first attempt and with
retries), and how many spans were sent and acknowledged. Every service name starts with
``load-<run id>-``, so the stored count can be checked afterwards:

    SELECT count() FROM agenttel.spans WHERE service_name LIKE 'load-<run id>-%'

Run it from a separate machine or with spare cores: the client builds protobuf too.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import statistics
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field

import httpx
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.proto.common.v1.common_pb2 import AnyValue, KeyValue
from opentelemetry.proto.resource.v1.resource_pb2 import Resource
from opentelemetry.proto.trace.v1.trace_pb2 import ResourceSpans, ScopeSpans, Span, Status

MAX_RETRIES = 5


@dataclass
class Report:
    run_id: str
    target_rate: float
    batch: int
    started: float = field(default_factory=time.time)
    batches_sent: int = 0
    spans_sent: int = 0
    spans_acknowledged: int = 0
    first_attempt: Counter = field(default_factory=Counter)
    final: Counter = field(default_factory=Counter)
    retries: int = 0
    client_errors: Counter = field(default_factory=Counter)
    behind_schedule: int = 0  # batches that waited for a free slot
    latency_first: list[float] = field(default_factory=list)
    latency_total: list[float] = field(default_factory=list)

    def summary(self, warmup: float) -> dict:
        elapsed = time.time() - self.started

        def pct(values: list[float], q: float) -> float | None:
            if not values:
                return None
            if len(values) == 1:
                return round(values[0] * 1000, 1)
            return round(statistics.quantiles(values, n=100, method="inclusive")[q - 1] * 1000, 1)

        return {
            "run_id": self.run_id,
            "service_prefix": f"load-{self.run_id}-",
            "elapsed_s": round(elapsed, 1),
            "target_spans_per_s": self.target_rate,
            "achieved_spans_per_s": round(self.spans_acknowledged / elapsed, 1) if elapsed else 0,
            "batch": self.batch,
            "batches_sent": self.batches_sent,
            "spans_sent": self.spans_sent,
            "spans_acknowledged": self.spans_acknowledged,
            "status_first_attempt": dict(self.first_attempt),
            "status_final": dict(self.final),
            "retries": self.retries,
            "client_errors": dict(self.client_errors),
            "behind_schedule": self.behind_schedule,
            "warmup_s": warmup,
            "latency_ms_first_attempt": {"p50": pct(self.latency_first, 50), "p99": pct(self.latency_first, 99)},
            "latency_ms_with_retries": {"p50": pct(self.latency_total, 50), "p99": pct(self.latency_total, 99)},
        }


def _kv(key: str, value: str | int) -> KeyValue:
    any_value = AnyValue(int_value=value) if isinstance(value, int) else AnyValue(string_value=value)
    return KeyValue(key=key, value=any_value)


def build_batch(run_id: str, size: int, services: int, operations: int, error_rate: float) -> bytes:
    """One request: ``size`` server spans spread over the run's services and operations."""
    now = time.time_ns()
    by_service: dict[int, list[Span]] = {}
    for _ in range(size):
        service = random.randrange(services)
        operation = random.randrange(operations)
        duration_ns = int(random.lognormvariate(3.0, 0.6) * 1_000_000)  # median ~20 ms
        failed = random.random() < error_rate
        end = now - random.randrange(0, 1_000_000_000)
        by_service.setdefault(service, []).append(Span(
            trace_id=os.urandom(16), span_id=os.urandom(8),
            name=f"GET /load/{operation}", kind=Span.SPAN_KIND_SERVER,
            start_time_unix_nano=end - duration_ns, end_time_unix_nano=end,
            attributes=[_kv("http.request.method", "GET"), _kv("http.response.status_code", 500 if failed else 200)],
            status=Status(code=Status.STATUS_CODE_ERROR if failed else Status.STATUS_CODE_OK),
        ))
    request = ExportTraceServiceRequest(resource_spans=[
        ResourceSpans(
            resource=Resource(attributes=[_kv("service.name", f"load-{run_id}-{service}")]),
            scope_spans=[ScopeSpans(spans=spans)],
        )
        for service, spans in by_service.items()
    ])
    return request.SerializeToString()


async def send(client: httpx.AsyncClient, body: bytes, size: int, report: Report, warm: bool) -> None:
    started = time.perf_counter()
    for attempt in range(MAX_RETRIES + 1):
        sent_at = time.perf_counter()
        try:
            response = await client.post("/v1/traces", content=body)
        except httpx.HTTPError as exc:
            report.client_errors[type(exc).__name__] += 1
            await asyncio.sleep(1)
            continue
        code = response.status_code
        if attempt == 0 and warm:
            report.first_attempt[code] += 1
            report.latency_first.append(time.perf_counter() - sent_at)
        if code in (429, 503) and attempt < MAX_RETRIES:
            report.retries += 1
            await asyncio.sleep(float(response.headers.get("Retry-After", "1")))
            continue
        report.final[code] += 1
        if code == 200:
            report.spans_acknowledged += size
        if warm:
            report.latency_total.append(time.perf_counter() - started)
        return
    report.final["gave_up"] += 1


async def run(args: argparse.Namespace) -> dict:
    report = Report(run_id=args.run_id, target_rate=args.rate, batch=args.batch)
    headers = {"Content-Type": "application/x-protobuf"}
    if args.key:
        headers["X-AgentTel-API-Key"] = args.key
    interval = args.batch / args.rate
    slots = asyncio.Semaphore(args.concurrency)
    tasks: set[asyncio.Task] = set()
    limits = httpx.Limits(max_connections=args.concurrency, max_keepalive_connections=args.concurrency)
    async with httpx.AsyncClient(base_url=args.url, headers=headers, timeout=30, limits=limits) as client:

        async def one(body: bytes, warm: bool) -> None:
            try:
                await send(client, body, args.batch, report, warm)
            finally:
                slots.release()

        start = time.perf_counter()
        next_at = start
        last_print = start
        while (now := time.perf_counter()) - start < args.duration:
            if now < next_at:
                await asyncio.sleep(next_at - now)
            next_at += interval
            if slots.locked():
                report.behind_schedule += 1
            await slots.acquire()
            body = build_batch(args.run_id, args.batch, args.services, args.operations, args.error_rate)
            report.batches_sent += 1
            report.spans_sent += args.batch
            task = asyncio.create_task(one(body, warm=time.perf_counter() - start >= args.warmup))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
            if time.perf_counter() - last_print >= 30:
                last_print = time.perf_counter()
                print(json.dumps({
                    "t": round(last_print - start), "sent": report.spans_sent,
                    "acked": report.spans_acknowledged, "final": dict(report.final),
                    "behind": report.behind_schedule,
                }), flush=True)
        await asyncio.gather(*tasks)
    return report.summary(args.warmup)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", default="http://127.0.0.1:4318")
    parser.add_argument("--key", default=os.environ.get("AGENTTEL_INGEST_KEY", ""))
    parser.add_argument("--rate", type=float, default=2000, help="spans per second")
    parser.add_argument("--duration", type=float, default=600, help="seconds")
    parser.add_argument("--warmup", type=float, default=30, help="seconds left out of the latency figures")
    parser.add_argument("--batch", type=int, default=512)
    parser.add_argument("--concurrency", type=int, default=8)
    parser.add_argument("--services", type=int, default=10)
    parser.add_argument("--operations", type=int, default=20)
    parser.add_argument("--error-rate", type=float, default=0.01)
    parser.add_argument("--run-id", default=uuid.uuid4().hex[:8])
    parser.add_argument("--out", help="also write the report to this JSON file")
    args = parser.parse_args()
    summary = asyncio.run(run(args))
    text = json.dumps(summary, indent=2)
    print(text)
    if args.out:
        with open(args.out, "w") as f:
            f.write(text + "\n")


if __name__ == "__main__":
    main()
