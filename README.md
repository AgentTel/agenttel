# AgentTel

**Agents do the SRE work. You ship.**

AgentTel is open source and runs on your own machine. Send it OpenTelemetry traces and two agents get
to work:

- **The SLO agent** proposes SLOs (reliability targets, such as 99.9% of requests succeeding) from your
  real traffic and shows the math. It tracks the ones you accept, and alerts when failures come too
  fast to keep one.
- **The Error Budget agent** warns you as a budget, the failures a target allows, runs down. It asks you
  before it records a deploy freeze: a note for your team, which doesn't block deploys.

No SDK. No LLM key. No usage data sent. Nothing becomes an SLO until you accept it.

It's for teams that send OpenTelemetry but have no SLOs, or have SLOs nobody keeps up to date.

![A proposed SLO in AgentTel, with the traffic and the math behind its target](.github/images/proposal.png)

AgentTel is pre-1.0. Read the [known limits](#known-limits) before you rely on it.

## Quickstart

You need Docker with Compose v2.20 or newer, and at least 4 GB of memory for Docker. We haven't
measured a first build, which may need more.

**1. Start it, with demo traffic.**

```bash
git clone https://github.com/AgentTel/agenttel.git
cd agenttel
docker compose --profile demo up -d --build
```

If it stops with `port is already allocated` or `address already in use`,
[choose another port](#what-it-starts) and run it again.

Have your own app already? Leave out `--profile demo` and go to
[Connect your app](#connect-your-app) once you've signed in.

**2. Sign in.** The first start creates an `admin` account and prints its generated password once:

```bash
docker compose logs backend | grep -A6 "created the admin account"
```

If that prints nothing, for example because you changed a port after a first try, or if you lost the
password, get a new one:

```bash
docker compose exec backend agenttel reset-password admin
```

Open http://localhost:3000 and sign in as `admin`. That log can keep the password until the backend
container is recreated, so change it once you're in: **Change password** is the key icon at the
bottom of the sidebar. To choose it yourself, set `DEFAULT_ADMIN_PASSWORD` in a `.env` file next to
`docker-compose.yml` before the first start.
Sign-up is off: add teammates under **Settings → Team**.

**3. Review the proposals.** The SLO agent proposes an availability SLO for a demo operation once its
requests show what target they support: the first after about 5 minutes, and half of the eight within
the hour. `POST /login` fails 1% of its requests, so it needs a few thousand of them, about two hours.
`POST /payments` fails in bursts (below): its proposal usually comes just after its first burst, at a
low target, or else about 7 hours in. `POST /cart` and `POST /checkout` fail about 0.5% of theirs,
right at the 99.5% line for their tier, so theirs usually wait for a day of data. The SLO agent's
**Activity** says what each operation is waiting for. Latency SLOs come
once an operation has 5 hours with requests, about 5 hours in. They wait for you under **Decisions**,
and on its first day an availability proposal is re-checked every hour, so its target can rise as
requests come in.
Accept a few, then open **SLOs** to see their budgets and burn rates. Starting 15 minutes in, and every
20 minutes after that, `POST /payments` fails a quarter of its requests for 3 minutes, so an SLO you
accepted on it burns budget. The Error Budget agent stays quiet at first: budget zones, warnings and
freeze requests start after 24 hours of history.

To see a burn alert, create an SLO on `accounts GET /me` at 99.9%, then start a 5-minute
[demo outage](examples/traffic-generator/README.md#start-a-demo-outage).
On a new install, start it after the first 15 minutes; the alert fires about 2 minutes later. It
spends that SLO's budget: after 24 hours the Error Budget agent asks for a freeze on `accounts`.

To stop the demo traffic and keep everything else running:

```bash
docker compose --profile demo stop traffic-generator
```

The demo services stay listed, because there is no way to delete a service yet. To start over,
`docker compose --profile demo down -v` removes the containers and the volumes that hold AgentTel's
data. With `--rmi local` added, it also removes the images it built: the backend, the ingest service,
the web app, the traffic generator and PostgreSQL. The images it pulled, such as Redis and ClickHouse,
stay, since other projects may use them.

**`down` leaves the database dumps in `./backups`.** A dump holds the ClickHouse ingest and reader
passwords, your notification channels' secrets in clear, and the saved LLM key and, unless you set
`JWT_SECRET_KEY` yourself, the JWT secret that decrypts it
([SECURITY.md](SECURITY.md#store-passwords)), so delete them by hand:

```bash
find backups -name 'agenttel-*.sql.gz*' -delete
```

The dumps belong to whoever owns `./backups`, which in a clone is you. If Docker had to create
`./backups`, root owns it and the dumps, and reading, restoring or deleting them needs `sudo`, as in
`sudo find backups -name 'agenttel-*.sql.gz*' -delete`.

### What it starts

PostgreSQL, ClickHouse, Redis, a backup service, the backend, the ingest service and the web app.
`--build` builds the images on your machine from the clone, so the first run takes longer than later
ones. Keep it after a `git pull`, so the images match the code. `--profile demo` adds a
[traffic generator](examples/traffic-generator/README.md) that sends plain OpenTelemetry spans from
three demo services. The store passwords are generated on the first start: see
[SECURITY.md](SECURITY.md#store-passwords). The backup service writes a daily database dump to
`./backups`: see [Back up, restore, upgrade](#back-up-restore-upgrade).

It uses five ports, all on `127.0.0.1`. If another program holds one, `up` fails: choose another in a
`.env` file next to `docker-compose.yml`, and run the command again.

| Port | For | To move it, set |
|---|---|---|
| 3000 | Web app | `UI_PORT` |
| 4318 | Where your apps send data (OTLP) | `OTLP_PORT` |
| 8000 | Backend API | `API_PORT` |
| 5433 | PostgreSQL | `POSTGRES_PORT` |
| 6380 | Redis | `REDIS_PORT` |

After moving a port, use yours wherever this page says `localhost:3000`, port 3000 or `localhost:4318`.

Messages to your notification channels end with a link back to the web app, at `http://localhost:3000`
or your `UI_PORT`. If people open it at another address, set `FRONTEND_URL` to that address in `.env`;
set it to nothing for no link.

## What you see

| Screen | What's on it |
|--------|--------------|
| **Home** | The agents and what they're doing, beside a setup checklist that stays until data, services and SLOs exist and a budget has 24 hours of history. Then Decide, Observe and Action tabs take its place |
| **Decisions** | What the agents need from you. A proposal shows its targets and, one click away, the evidence: the baseline, the budget left at that target, the agent's reasoning and how long the traffic behind it ran. You can accept it, change the target, or say not now |
| **SLOs** | Each SLO's budget, burn rate and status |
| **Services** | Your services as a list, or as a map built from your traces |
| **Traces** | All, slow and error traces |
| **Report** | A reliability report over a time span |
| **Agents** | A page for each built-in agent, listed in the sidebar: an overview, its decisions, its activity and its settings |
| **Settings** | General, Team, Connect your app (ingest keys), Agent policies, LLM, LLM usage, Notifications (Slack, webhook, email and PagerDuty channels) and Audit log |
| **Ask Agent** | A chat in the sidebar about your services, SLOs and approvals. With no LLM key it answers from built-in rules: what needs you, which SLOs are burning, what's waiting, how to connect an app and whether it's safe to deploy a service. With a key, the LLM answers operators and admins, within each tenant's hourly and daily token budget (`LLM_BUDGET_PER_AGENT_*`); viewers get the built-in rules |

The **SLO agent** proposes availability and latency SLOs where the data supports them, then tracks
budgets and burn rates and alerts when a budget burns too fast.

The **Error Budget agent** puts each service in a budget zone, warns as a budget runs down, and asks
you before recording a deploy freeze on a service that stays in the red zone. It lifts a freeze it
recorded once the budget is out of the red zone and back above 15%, and asks you instead if what the
service's SLOs count has changed since the freeze.

## Connect your app

Plain OpenTelemetry works: there's no SDK to add. Create an ingest key under **Settings → Connect your
app** (choose **Connect another app** if the demo is running), then set the variables every OpenTelemetry SDK reads:

```bash
export OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318
export OTEL_EXPORTER_OTLP_HEADERS=X-AgentTel-API-Key=<your-ingest-key>
export OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
export OTEL_SERVICE_NAME=checkout-api
```

The address depends on where your app or Collector runs:

| It runs | Send to |
|---|---|
| Directly on this machine | `http://localhost:4318` |
| In a container, in another Compose project on this machine | `http://agenttel:4318`, once it has joined AgentTel's network |
| On another machine, or in Kubernetes | `https://<your AgentTel hostname>`, through your own TLS proxy in front of port 3000 |

Inside a container, `localhost` is the container itself. To join AgentTel's network, add this to
**your** project's `docker-compose.yml`:

```yaml
services:
  otel-collector:              # your Collector's service name
    networks:                  # with any other networks it's on already
      - default
      - agenttel

networks:
  agenttel:
    external: true             # AgentTel creates it
    name: agenttel-otlp
```

Only the ingest service is on that network, not PostgreSQL, Redis or ClickHouse. A container that joins
can reach that service's `/metrics` page and the other containers that joined, so join only containers
you trust. If you set `OTLP_PORT`, the network's name ends in that port, such as `agenttel-otlp-14318`;
the address stays `http://agenttel:4318`.

The docs have [Collector settings](https://agenttel.dev/docs/plain-opentelemetry/),
[a proxy example](https://agenttel.dev/docs/self-hosting/security/#4-put-tls-in-front), and a walkthrough
with the [OpenTelemetry Demo](https://agenttel.dev/docs/opentelemetry-demo/).

On its first day an operation needs about 10 requests a minute to get a proposal. Its availability
target rests on its requests so far: about 900 if none fail, and roughly 5,000 to 55,000 if 1 to 3%
fail. The count doesn't rise smoothly with the rate: 2% failing needs about 9,300, and 2.2% about
28,000. One failing about 0.5%, right at the 99.5% line, can wait for a day
of data, which is the longest any waits. The SLO agent's **Activity** says what each operation is
waiting for. You can also create an SLO yourself under **SLOs**.

From the spans alone, AgentTel works out services and operations, error rates (span status `ERROR`,
or an HTTP 5xx on a server span), latency percentiles and, once 24 hours of data exist, baselines.

It accepts OTLP over HTTP, as protobuf or JSON. For gRPC, put an OpenTelemetry Collector in front of
it.

## What the SDK adds

The [AgentTel SDK](https://github.com/AgentTel/agenttel-sdk) is optional. It sends the same spans
plus `agenttel.*` attributes, and the agents use them for:

- **Service tier.** It sets the ceiling on a proposed availability target: 99.99% for critical,
  99.9% for standard, 99% for background. With an LLM, an operation's first proposals come from the
  model, which is given the tier as guidance and held to the same ceiling. Without the SDK a service
  is standard.
- **Baselines** (`agenttel.baseline.*`). An operation with one doesn't wait for 50 spans, and its
  proposals aren't marked provisional.
- **Declared dependencies** of a service.
- **Deploys.** The SDK's startup log is recorded as a deploy when it names a new version.

When a value can come from both, AgentTel uses the one it computed from your spans first.

## An LLM is optional

With no key, the agents run on their built-in rules. To add one, go to **Settings → LLM** and choose
Anthropic, OpenAI, Google Gemini, or a local or other OpenAI-compatible server. You can also set
`LLM_PROVIDER` (`anthropic`, `openai` or `gemini`) and `LLM_API_KEY` in `.env` before you start the
stack; a key saved in Settings takes their place.

The agents then send the service and operation names and numbers they're analysing to the provider
you chose. **Ask Agent** sends your question and context from your install to that provider too:
service and operation names and numbers, SLO names, statements and budgets, proposals, pending
approvals and agent status.

## Your data

AgentTel sends no usage data. While it runs, its backend connects out only where you tell it to: your
LLM provider, your notification channels, MCP servers if you turn those on, and AWS Secrets Manager
if you give a setting as a secret's ARN ([SECURITY.md](SECURITY.md#secrets)). Your data stays in
the stack you run: spans, logs and metrics in ClickHouse, the default telemetry store, and SLOs,
decisions, settings and the audit log in PostgreSQL. Your retention settings decide how long
telemetry, the audit log and notification history stay:
[what retention does](ROADMAP.md#retention). Retention doesn't remove services,
operations, SLOs, decisions, agent memory or user accounts.

AgentTel stores span attributes and log text without redacting them, and anyone signed in, a viewer
too, can read span attributes in **Traces**, including any `Authorization` header or token in a URL
that your instrumentation records. To keep those out, remove or mask them before they reach
AgentTel, for example with the OpenTelemetry Collector's attributes or redaction processor:
[handling sensitive data](https://opentelemetry.io/docs/security/handling-sensitive-data/).

On a fresh install on a Mac with Docker Desktop, with the demo traffic running, the stack used about
770 MiB of memory 2 minutes after it was healthy, about 870 MiB 8 minutes later and about 1.1 GiB
after 50 minutes. Ten minutes after the traffic stopped it still used about 1.1 GiB, about 600 MiB of
it ClickHouse. With the app open in a browser and an app sending its own spans, it used about 1.7 GiB.
Each figure is the sum of `docker stats` for every running service except the backup service.

## Back up, restore, upgrade

The backup service writes a `pg_dump` of the database to `./backups` in your clone: the first once
AgentTel has set up its database schema, then about once a day. The folder and each dump can be read
only by their owner. It deletes dumps older than 7 days, and keeps the newest whatever its age.
`docker compose logs postgres-backup` shows each backup and any that failed.

Leave out `--profile demo` in the commands below if you don't run the demo traffic.

To back up now, outside the daily schedule:

```bash
docker compose exec -T postgres-backup /usr/local/bin/backup.sh
```

To restore a dump, stop the services that write to the database, check that the dump is whole, load
it, then recreate the services: the backend and ingest read their secrets from the database when
they start, and the demo traffic generator reads its ingest key only at start.

```bash
docker compose stop backend ingest
gzip -t backups/agenttel-YYYYMMDD-HHMMSS.sql.gz &&
gunzip -c backups/agenttel-YYYYMMDD-HHMMSS.sql.gz |
  docker compose exec -T postgres psql -v ON_ERROR_STOP=1 --single-transaction -U agenttel -d agenttel
docker compose --profile demo up -d --force-recreate
```

If `gzip` or `psql` prints an error, nothing was restored and the database is as it was:
`gzip -t` stops on a dump that is cut short or missing, and `psql` undoes the whole restore when a
statement fails.

Everything in PostgreSQL comes from the dump, accounts and ingest keys included, so a new install's
own admin password stops working and the dump's accounts sign in instead. The JWT secret comes from
the dump too, unless you set `JWT_SECRET_KEY` yourself.
Telemetry in ClickHouse isn't in any backup: restored into a new install, SLO budgets start over
from that install's first data. In that new install, the quickstart key is made again at
start, so Connect your app lists the dump's one as Revoked beside the new one. Waiting proposals are
re-checked against the new install's data, so their targets can change.

To upgrade, back up, note the commit you're on, then pull and rebuild:

```bash
docker compose exec -T postgres-backup /usr/local/bin/backup.sh
git rev-parse HEAD
git pull
docker compose --profile demo up -d --build
```

The backend updates both databases' schemas when it starts. To go back, `git checkout` the commit
you noted and restore the dump you took before upgrading, as above, adding `--build` to the last
command. If that restore stops on an error, the database is still the upgraded one: go back to the
newer code with `git checkout -` and run `docker compose --profile demo up -d --build` again.

## Known limits

- **OTLP over HTTP only.** gRPC needs a Collector in front.
- **Baselines need 24 hours,** unless the SDK sends them. Until an operation has a baseline or 24
  hours of data, its proposals are marked provisional. With under 50 spans in 5 minutes and no
  baseline, it gets no proposal.
- **A latency SLO isn't always offered.** If even the highest threshold the agent would propose,
  twice the normal p99, leaves no budget, it offers none for that operation and records why. If
  history can't be read, latency proposals wait for the next hourly look.
- **No burn alerts for the first hour** of a new install or operation, and the slowest alert waits 3
  days. A real outage can fire sooner.
- **Budget zones, warnings and freeze requests start after 24 hours of history.** Until then an SLO
  reads as warming up, unless a burn alert fires.
- **Freezes are advisory.** A freeze is a recorded decision. It doesn't stop a deploy, because
  AgentTel has no CI/CD integration.
- **A service can't be deleted yet.**
- **A sign-in lasts 60 minutes; set `JWT_EXPIRE_MINUTES` to change it.**
- **Sign-in is basic.** There's no SSO or MFA. Past 10 failed sign-ins at one account, from any
  addresses, it takes one attempt every few seconds (4 at most) and refuses the rest with 429; one
  address gets 10 at an account and 100 in all every 15 minutes. A login token stays
  valid for its 60 minutes even after signing out. Changing or resetting a password ends every
  sign-in made before it; API keys keep working until deleted, and ingest keys until revoked.
  Deactivating a user cuts off their sign-ins and API keys at once.
- **Point uptime checks at `/health`, and load balancers at `/health/ready`.** `/health` answers 503
  when PostgreSQL, or Redis when it's configured, doesn't answer. `/health/ready` answers 503 only
  when PostgreSQL is down, as requests are still served while Redis is. Neither checks ClickHouse.
- **Logs are stored but can't be searched.** There are no host or container metrics.
- **Images are built on your machine,** from your clone, and we haven't timed a first build.

[ROADMAP.md](ROADMAP.md#known-limits) lists more.

## More

- [ROADMAP.md](ROADMAP.md): what's included, what's next and what AgentTel can't do yet.
- [CONTRIBUTING.md](CONTRIBUTING.md): how to run the tests and send a change.
- [SECURITY.md](SECURITY.md): how to report a vulnerability, and how secrets and accounts work.
- [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)

## License

Apache-2.0: see [LICENSE](LICENSE) and [NOTICE](NOTICE). Copyright AgentTel Ltd.

Created by [Rohit Kumar](https://github.com/rrohitramsen).
