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
