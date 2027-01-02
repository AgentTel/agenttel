# Load harness

A load generator shaped like a fleet of services, and the scripts that run it against the compose stack, record what
ingest, the telemetry store, the agents and the containers do, and summarize it. Anyone can run it against their own
install, measured on their own machine.

```
scripts/loadtest/
  cmd/fleet, fleet/   the generator: fleet send, fleet summarize (Go, no dependency but the OTLP protobufs)
  compose.yml         over the root docker-compose.yml: the generator (loadgen) and a Collector gateway
  gateway.yaml        the gateway's configuration
  run.sh, record.sh   one load step: bring up, send, record, summarize, take down
  testdata/           golden batches the generator makes for fixed flags; summarize's fixtures
```

## What it sends, and why

`fleet send` plays a fleet: `--services` services named `svc-0001`, `svc-0002`…, each with `--ops-per-service`
operations (`GET /api/r0001`, with `http.route`), each operation with its own latency profile: a log-normal median
around `--latency-ms`, and each request log-normal around its operation's median. Each service calls `--deps`
services of a higher index, chosen by the seed, so the call graph has no loop.

A request at a service is one trace: a SERVER root span with `http.request.method`, `http.route` and
`http.response.status_code`, then `--spans-per-request` − 1 CLIENT children, each inside the root's time, calling
the service's dependencies in turn (`peer.service`, `server.address`) and its database (`db.system.name`,
`server.address`, and `db.system` as well, as older SDKs send it and many send both during the semantic conventions'
transition). A called service's own SERVER spans are in its own traffic, so each service sends exactly `--rps`
requests per second. Requests at a pod are evenly spaced, from a seeded offset.

**Errors.** A SERVER span fails with `--error-rate`: status ERROR, and for half of them `http.response.status_code`
500 too. Children never carry the error.

**Head sampling, as an SDK does it** (the OpenTelemetry probability sampling spec). Each trace id is random, with
the W3C random trace-id flag set in each span's flags. With `--sample-ratio p` below 1 the rejection threshold is
T = 2^56 − round(p × 2^56); a trace is kept when R, the trace id's least significant 56 bits, is at least T, and
every kept span carries tracestate `ot=th:<T>` (14 hex digits with trailing zeros removed, so `th:c` for 0.25). The
server weighs each kept span 2^56 / (2^56 − T) = 1/p. Dropped traces are never built. `--sample-ratio 1` writes no
`th`. SDKs round the threshold to 4 hex digits by default, the precision the spec recommends; the generator writes
all 14, so the threshold is the one `--sample-ratio` gives to 56 bits, and the weight the server reads is 1/p to
that precision, which the golden batches' test checks.

**Export, as the SDK's batch span processor does it.** Each (service, pod) sender has its own queue: a trace's spans
join it when the trace ends, and the queue goes every `--export-interval` (the SDK's `scheduledDelayMillis`, 5 s) or
at once when it holds `--max-batch` spans (`maxExportBatchSize`, 512). Each sender's timer starts at its own seeded
point in the interval, as pods started at different times would, so a fleet's exports are spread over it. Past 2048 spans (`maxQueueSize`) spans are
dropped and counted. One request per export, with the resource (`service.name`, `service.instance.id`,
`deployment.environment.name=loadtest`) and the `X-AgentTel-API-Key` header. The senders are paced by the wall
clock: a sender step that starts more than a step late is counted as `behind`, and spans always keep the times they
were made for, so late spans are never sent as if on time.

JSON follows OTLP's JSON encoding, not protobuf's JSON defaults: trace and span ids as hex, enums as integers, keys
in lowerCamelCase. With `--max-retries` above 0 a refused export is retried as OTLP says: on 408, 429, 502, 503 and
504 (and a request with no answer), after `Retry-After` when a 429 or 503 gives one, else with exponential backoff.
With 0, a refusal is counted by its code and the batch dropped.

**Scenarios.** The chosen services are the `--scenario-services` services the most others call. Inside the window
(`--scenario-start` after the start, for `--scenario-seconds`):

- `error-burst`: the chosen services' SERVER spans fail at `--scenario-factor` (an error rate; 0 means 0.5).
- `slow-dependency`: calls to the first chosen service take `--scenario-factor` times as long (0 means 10), and so do
  their callers' SERVER spans.
- `new-operations`: each chosen service gets one new operation name (`GET /api/n0001`, …) every minute.

### `fleet send` flags

| Flag | Default | What it sets |
|---|---|---|
| `--services` | 100 | Services in the fleet |
| `--ops-per-service` | 20 | Operations per service; refused above 1000, the server's per-service cap |
| `--rps` | 30 | Requests per second at each service |
| `--spans-per-request` | 6 | Spans in each request's trace: the SERVER root and its CLIENT children |
| `--pods` | 3 | Senders per service, each with its own queue |
| `--export-interval` | 5s | How often each sender exports (`scheduledDelayMillis`) |
| `--max-batch` | 512 | Spans per export at most; a full batch goes at once (`maxExportBatchSize`) |
| `--error-rate` | 0.005 | Share of SERVER spans that fail |
| `--latency-ms` | 40 | Median SERVER span duration, in milliseconds |
| `--deps` | 2 | Services each service calls |
| `--sample-ratio` | 0.1 | Head sampling probability; below 1 each kept span carries `th` |
| `--encoding` | protobuf | `protobuf` or `json` |
| `--gzip` | true | Gzip each request body |
| `--endpoint` | http://ingest:4318/v1/traces | The OTLP/HTTP traces URL |
| `--key-file` | /data/quickstart-ingest-key | File holding the ingest key, surrounding whitespace trimmed; empty for none |
| `--duration` | 15m | How long to send |
| `--seed` | 1 | Seed for the fleet, its ids, errors and latencies |
| `--max-retries` | 0 | Retries of a refused export; 0 counts it and drops the batch |
| `--report-every` | 10s | How often to write a report line |
| `--out` | stdout | Where report lines go: `stdout` or a file |
| `--scenario` | none | `none`, `error-burst`, `slow-dependency` or `new-operations` |
| `--scenario-start` | 5m | When the scenario starts, after the send starts |
| `--scenario-seconds` | 300 | How long it lasts |
| `--scenario-services` | 1 | How many services it chooses |
| `--scenario-factor` | 0 | `error-burst`: the error rate (0: 0.5); `slow-dependency`: the duration multiplier (0: 10) |
| `--start-time` | now | A fixed RFC 3339 start, for the golden batches |

The defaults describe a fleet of 100 services of 20 operations each, at 30 requests per second per service, three
pods each, instrumented with the SDK's batch defaults and 10 % head sampling. Change them to describe yours.

**The report.** Every `--report-every`, one JSON line over the interval since the last: `t` (Unix seconds),
`target_spans` (what the flags ask for, after head sampling), `built_spans`, `sent_spans` (in requests answered 2xx),
`requests` by status code, `transport_errors`, `ack_p50_ms`, `ack_p95_ms` and `ack_p99_ms`, `ack_hist` (counts by
the ack latency buckets), `queue_drops` and `behind`. The last line has the totals and every flag.

## Direct, or through a gateway

Direct, each sender posts to ingest (`http://ingest:4318/v1/traces`), as an SDK pointed at AgentTel does. With
`run.sh --gateway`, the senders post to an OpenTelemetry Collector (`gateway.yaml`): `memory_limiter`, then
`otlp_http` to ingest with the key read from the same file (by the `bearertokenauth` extension, which trims the
file's closing newline as the generator does) and retries. The exporter batches in its own sending
queue (`sending_queue` with `sizer: items` and `batch`: 8192 spans or 1 s), not with the `batch` processor, which
the Collector has deprecated. `--gateway-sampling <percent>` adds the `probabilistic_sampler` processor in
`mode: proportional`, which writes `th` too, so the server's weights stay right. The sending queue is in memory: a
production gateway also wants a persistent one, so a restart loses nothing.

## Running one step

From the repository root, with Docker Compose:

```bash
scripts/loadtest/run.sh --out results/s100 --project lt-s100 -- --services 100
scripts/loadtest/run.sh --out results/s100g --project lt-s100g --gateway -- --services 100
scripts/loadtest/run.sh --out results/s100 --project lt-s100 --dry-run -- --services 100   # prints the commands
```

`run.sh` builds the backend image (`LOADTEST_BACKEND_IMAGE`, from `backend/`) and the generator's image
(`LOADTEST_FLEET_IMAGE`, from `scripts/loadtest/`) once if they are missing (`--build` builds them again), brings up
`backend` and `ingest` (and `gateway`) in the project with `docker-compose.yml` and `compose.yml`, waits for both
`/health/ready`, starts `record.sh`, runs the generator for `--warmup` (5m) plus `--measure` (10m), writes the
measured window to `window.txt`, stops the recorder, runs `fleet summarize` in the generator's image and writes
`setup.json`. Then `docker compose down`, which keeps the project's volumes; `--keep` leaves the stack up. If the step
fails or is stopped, the same `down` runs at once. Ports come from the environment (`UI_PORT`, `API_PORT`,
`OTLP_PORT`, `POSTGRES_PORT`, `REDIS_PORT`), as compose reads them. The generator reads the ingest key from the
`agenttel-data` volume, as the demo traffic generator does.

**A matrix** is one step per fleet size (or gateway, or scenario), each in a new project so each starts on an empty
store, one after another on an otherwise quiet machine:

```bash
for n in 10 50 100 200; do
  scripts/loadtest/run.sh --out "results/s$n" --project "lt-s$n" -- --services "$n"
done
```

`fleet summarize results` summarizes every step folder in `results/` at once.

## What it records, and how the summary reads it

Every 10 s, `record.sh` keeps the `agenttel_*` lines of the backend's and ingest's `/metrics` (a scrape that fails
or times out leaves no file, so it is never read as zeros), `docker stats` for the project's containers, each
container's cgroup `anon` memory (`memory.stat`; not the generator's or the gateway's, whose images have no shell),
each container's `OOMKilled` and restart count, and once each container's CPU and memory limits; when it stops, the
project's `oom` events (ingest restarts itself, so `OOMKilled` alone can miss a kill). It never reads container
logs.

`fleet summarize <dir>` writes `summary.json` and `summary.md`:

- **The generator:** spans/s and requests/s achieved against the target, status shares (2xx, 429, 503, other) and ack
  p50 and p99, from the report lines inside the measured window.
- **`/metrics`:** the difference between the first scrape at or after the window's start and the last at or before
  its end, from whichever of the backend and ingest has the series (both can expose a family, each with its own
  labels). Quantiles come from the histogram buckets' differences, with linear interpolation inside a bucket, as
  Prometheus's `histogram_quantile` does: ingest request seconds p50 and p99, store write seconds p99 for spans,
  spans by outcome, shed requests, the aggregate and derive passes' p95.
- **Containers:** CPU mean and max, `anon` max, and `docker stats` memory max over the window; OOM kills and
  restarts over the whole step.

A family the server doesn't expose is written as "not exposed by this server", never 0. A multiprocess `/metrics`
leaves a labeled family out until it has a sample, so a family missing beside one added with it (the phase, lag and
over-interval families together) reads as 0. A counter or histogram lower at the last scrape than at the first (the
container restarted, so its samples went) is written as "reset during the window", never as a difference. A "max"
from a histogram is the upper bound of the highest bucket any observation reached, and says so (`≤ 30 s`).

A step whose generator was `behind` in more than 5 % of its report lines, or built under 95 % of its target, is
marked **generator-bound** at the top: its figures say what the generator could send, not what the server can take.
What the server refused (429, 503) is in the status shares, and doesn't make a step generator-bound.

## Reading the agent figures

For each agent, the summary gives its cycle seconds (p50, p95 and the largest bucket reached) and its cycles by
outcome, and, from a server that exposes them (`agenttel_agent_phase_seconds`, `agenttel_agent_cycle_lag_seconds`,
`agenttel_agent_cycles_over_interval_total`), each phase's p95, its lag p95 and its cycles over interval. From a
server that doesn't, those read "not exposed by this server".

- **Phases** say where a cycle's time goes: observe is its reads of the store, reason its analysis (an unchanged
  analysis is reused, with no reason phase), decide and act its actions, learn what it keeps.
- **Lag** is how long after its interval was up a scheduled cycle started. One task runs every agent for every tenant
  in turn, so a slow cycle makes the next ones start late: lag rising with load means cycles are queueing.
- **Cycles over interval** are scheduled cycles that took longer than their interval.

## The limits of a run

- A new stack has no history, so the SLO agent reads less than it does with 14 days of data, and its baselines are
  new.
- There are no SLOs unless you create them: on a new stack the agents work from proposals.
- On one machine the stack and the generator share its CPUs: `summarize` records the generator's own CPU, and a
  generator-bound step says so.
- `docker stats` memory counts the page cache; the cgroup's `anon` is the memory a process holds, and the one to
  compare with a limit.
- The compose file's limits are a laptop's. Results from other limits must say them (`setup.json` has the limits in
  force).

## What a published result must state

The commit; the image ids; the machine, its CPUs and memory; Docker's CPUs and memory and the containers' limits;
every flag; the warm-up and the measured window; the number of repeats; and `setup.json` beside `summary.json`.
`run.sh` writes all of it but the number of repeats to `setup.json`; the result states that itself.
