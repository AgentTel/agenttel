# Roadmap

What's included, what's next and what AgentTel can't do yet. There are no dates here: a thing
ships when it passes its checks.

## What's included

Everything in this repository stays Apache-2.0, and you host it yourself.

| Part | What it does |
|---|---|
| **SLO agent** | Availability and latency SLO proposals, budgets, burn rates, burn-rate alerts |
| **Error Budget agent** | Per-service budgets and zones, budget warnings, freeze recommendations |
| **Platform** | OTLP ingest, storage, the web app, the decision queue, the audit log, notifications (Slack, webhook, email), MCP endpoints (off by default), viewer, operator and admin roles, and one team per install by default; multi-tenant sign-up is there but off |
| **Retention** | Yours to set: [what it does](#retention-on-your-own-install) |
| **LLM** | Bring your own (Anthropic, OpenAI, Google Gemini, an OpenAI-compatible server), or run with none |

## Retention on your own install

You set how long your data stays, and we put no ceiling on it. A pass runs 5 minutes after start and
every 24 hours after that, and removes what's older than these settings:

| Setting | Default | What it covers |
|---|---|---|
| `RETENTION_RAW_DAYS` | 30 days | Raw spans and metric points |
| `RETENTION_ROLLUP_DAYS` | 90 days | Per-minute rollups and health scores |
| `RETENTION_EVENT_DAYS` | 30 days | Logs and notification history |
| `RETENTION_AUDIT_DAYS` | 365 days | The audit log |

A setting of 0 keeps what it covers forever, telemetry included. Two things have their
own period: hourly rollups are kept for 395 days, and database dumps in `./backups` are deleted after
7 days while the backup service runs, with the newest always kept.

A setting applies to everything already stored, whenever it was written. ClickHouse removes telemetry a
whole day at a time (a month, for hourly rollups), at the first pass after all of it is older than the
setting.

## Next

- **More agents,** each taking on one SRE job, built on the same plugin API as the SLO and Error
  Budget agents.
- **An opt-in usage ping,** off until you say yes at a first-run prompt, with its payload documented.
  Today AgentTel sends no usage data at all.
- **Proxy support** for notification channels.

## Known limits

AgentTel is pre-1.0, so settings and APIs can change.

### Telemetry

- **OTLP over HTTP only.** gRPC isn't accepted; put an OpenTelemetry Collector in front.
- **Application telemetry only:** spans, metrics and logs. There are no host or container metrics.
- **Logs are stored but can't be searched.** No screen or agent reads them yet.
- **A service can't be deleted.** To start clean, remove the volumes with `down -v`, which deletes the
  data they hold. It doesn't touch the database dumps in `./backups`, so delete those by hand.
- **Detected deploys need `service.version`.** Without it, and without the SDK's deploy log, only
  deploys posted to `POST /api/deployments` are known. A rollback to a version the service already
  ran is known only when it's posted.

### SLOs and budgets

- **Baselines need 24 hours,** unless the SDK sends them. Until an operation has a baseline or 24
  hours of data, its proposals are provisional.
- **Proposals need 50 spans in 5 minutes,** unless a baseline exists.
- **A latency SLO isn't always offered.** If even the highest threshold the agent would propose,
  twice the normal p99, leaves no budget, it offers none for that operation and records why. The
  normal p99 comes from the median of the last 14 days' hourly p99s, so an operation that got slower
  and stayed slower gets no latency proposal until the slow hours are about half of those days. If
  history can't be read, latency proposals wait for the next hourly look.
- **Rolling windows only.** A window is 7, 28, 30 or 90 days (an accepted proposal gets 30), and
  there are no calendar-aligned windows.
- **A new operation's alerts wait for their window.** A new install or operation has no burn alerts
  for its first hour, and the slowest alert waits 3 days. The exception is a real outage: after 15
  minutes and at least 100 requests, the fastest alert can fire if the burn has already spent its
  share of the budget.
- **An undelivered alert retries with no backoff.** It's decided again at most once a cycle (30 s by
  default), and each try writes one audit row.
- **A latency threshold is good to about 2%,** the histogram's bucket width. Requests just over a
  threshold can count as under it. In our tests the histogram read 1% to 14% fewer slow requests than
  the raw spans.
- **A failed request that's fast counts as fast** in a latency SLO, so a fail-fast outage can improve
  latency. Keep an availability SLO alongside it.
- **Fast burns can page late at low traffic.** A page needs at least 5 bad requests in its long
  window and 2 in its short one. In simulated 15x burns on a 99.9% SLO at 10 to 30 requests a
  minute, half the pages came within about an hour, as they would without those floors. On a 99.99%
  SLO, half took over 2.5 hours at 30 requests a minute and over 5 hours at 10; at 100 a minute,
  about an hour.
- **Sampled spans can clear the low-traffic floors.** Sampling weights count as requests, so one slow
  span at 1% sampling can fire an alert.
- **An operation that serves nothing counts every span.** A budget counts an operation's SERVER and
  CONSUMER spans, spans with no kind, and INTERNAL spans with no parent. An operation with no SERVER,
  CONSUMER or no-kind span in the last 90 days counts all its spans, client calls included. An
  INTERNAL span that lost its parent counts beside what was served.
- **A run-out forecast assumes traffic carries on.** A surge that has ended reads too soon, a lasting
  rise reads late, and a weekly job can read critical days early. The alert itself isn't affected.
- **Budgets need SLOs.** Until you accept some, the Error Budget agent has nothing to do.
- **Budget zones, warnings and freeze requests start after 24 hours of history.** Until then an SLO
  reads as warming up, unless a burn alert fires.

### Freezes

- **Freezes are advisory.** A freeze is a recorded decision, not a lock on your pipeline. AgentTel has
  no CI/CD integration, so nothing stops a deploy on its own.

### Running it

- **Images are built on your machine,** from your clone (`up --build`), and we haven't timed a first
  build or measured its memory. Our timing for the first proposal starts after the images are built:
  on a Mac with Docker Desktop, the demo's first proposal came about 6 minutes after its traffic
  started.
- **Ports are bound to `127.0.0.1`, with no TLS.** The stack publishes 3000, 4318, 8000, 5433 and 6380,
  and `up` fails if another program holds one: set `UI_PORT`, `OTLP_PORT`, `API_PORT`, `POSTGRES_PORT`
  or `REDIS_PORT` in `.env` to move it. To reach AgentTel from another machine, put your own TLS proxy in
  front of port 3000, which serves the web app and OTLP.
- **Channel delivery ignores `HTTP_PROXY` and `HTTPS_PROXY`.**
- **Changing retention means editing `docker-compose.yml`.** Compose doesn't pass the `RETENTION_*`
  settings through from `.env` yet, so add them to the backend's `environment`.
- **Local models are tested against a stand-in server.** The OpenAI-compatible path has tests, but we
  haven't recorded a run against a real local model server.

### Extending it

- **The plugin API is experimental.** Every agent is a plugin, a `register(ctx)` function
  ([`plugins.py`](backend/agenttel_server/plugins.py)). The SLO and Error Budget agents are built in,
  and an installed package adds its own through the `agenttel.plugins` entry point group. The API can
  change in any minor release. A plugin declares the API version it was built for as
  `AGENT_API_VERSION` (1 today), and one built for another version, or that declares none, isn't
  loaded: the server log says why.
