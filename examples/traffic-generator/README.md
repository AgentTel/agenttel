# Demo traffic generator

A small Python app that sends steady traffic from three services to AgentTel,
using only the OpenTelemetry SDK (no AgentTel SDK). It gives a fresh install
something for the agents to work on: availability SLO proposals starting about 5
minutes in and latency ones about 5 hours in, then error budgets and burn rates.

| Service | Operations |
|---------|------------|
| `storefront` | `GET /products`, `GET /products/{id}`, `POST /cart` |
| `checkout` | `POST /checkout`, `POST /payments`, `GET /orders/{id}` |
| `accounts` | `POST /login`, `GET /me` |

Each operation gets about 1 to 3 requests per second with a small error rate.
Some errors are HTTP 5xx responses, some are spans with an `ERROR` status, the
two ways real apps report them.

Requests make calls, so the traces have several spans and the map under Services
has edges: `storefront` and `checkout` call `accounts` (a `CLIENT` span whose
`SERVER` child `accounts` exports, as a separate app would), and the services
call PostgreSQL (`catalog`, `orders`, `users`), Redis and an external payment
provider (`CLIENT` spans with `db.*` and `peer.service` attributes). A called
`accounts` request counts toward its own operation, so `GET /me` gets more
traffic than its own rate. Starting 15 minutes in, and every 20 minutes
after that, `POST /payments` fails a quarter of its requests for 3 minutes.

## Run it with Docker Compose

From the repository root:

```bash
docker compose --profile demo up -d --build
```

The backend writes an ingest key for the generator to the shared `agenttel-data`
volume on start; the generator reads it from there. Without `--profile demo`,
the generator doesn't run.

To stop it:

```bash
docker compose --profile demo stop traffic-generator
```

The demo services and any SLOs you approved for them stay in AgentTel. There is
no way to delete a service yet, so to start clean, remove the volumes (this
deletes the data they hold, but not the database dumps in `./backups`, which you
delete by hand; on Linux that may need `sudo`) and start again:

```bash
docker compose --profile demo down -v
find backups -name 'agenttel-*.sql.gz*' -delete
```

## Start a demo outage

A demo outage runs only when you start it. For 5 minutes, every `accounts`
`GET /me` request fails (a span with an `ERROR` status), and so does each
`storefront` `POST /cart` and `checkout` `POST /checkout` request whose
`GET /me` call failed, so the errors start in `accounts` and show in its
callers. Outside an outage, a failed `GET /me` call doesn't fail its caller. To
start one:

```bash
docker compose --profile demo exec traffic-generator sh -c 'kill -USR1 1'
```

The generator logs
`Demo outage started by hand: accounts GET /me fails every request for 5 minutes`,
and `Demo outage over` when it ends. Starting one during an outage restarts its
5 minutes. The `POST /payments` bursts keep their schedule.

Its failures are real requests, and they count against SLOs and proposals like
any others:

- It moves `GET /me`'s numbers and its callers': on their first day, the hourly
  re-check can lower their proposed targets.
- It spends budget: about 1,140 failed `GET /me` requests (5 minutes at about
  3.8 a second, its own and its callers'), against about 330 a day that a 99.9%
  SLO on it allows, half of them already spent by its own small error rate.
  After 24 hours the Error Budget agent puts `accounts` in the red zone and asks
  for a freeze. It lifts the freeze by itself only once the budget is back above
  15%, about 10 days in at the generator's rates. Accepted `POST /cart` and
  `POST /checkout` SLOs spend budget too.

## Run it against another AgentTel

```bash
pip install -r requirements.txt
export OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318
export OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
export AGENTTEL_INGEST_KEY=<an ingest key from Settings → Connect your app>
python app.py
```

## Configuration

| Variable | Meaning |
|----------|---------|
| `OTEL_EXPORTER_OTLP_ENDPOINT` | AgentTel's ingest URL (port 4318); the exporter adds `/v1/traces` |
| `OTEL_EXPORTER_OTLP_PROTOCOL` | `http/protobuf` |
| `OTEL_EXPORTER_OTLP_COMPRESSION` | `gzip` (optional) |
| `AGENTTEL_INGEST_KEY` | The ingest key, sent as `X-AgentTel-API-Key` |
| `AGENTTEL_INGEST_KEY_FILE` | Or a file holding it (default `/data/quickstart-ingest-key`) |
