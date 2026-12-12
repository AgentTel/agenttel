# Contributing to AgentTel

Thanks for helping. Found a bug? Open an issue. For anything big, open an issue first, so we can agree
on the approach before you spend time on it.

Security problems don't go in a public issue: see [SECURITY.md](SECURITY.md).

Everyone taking part follows the [Code of Conduct](CODE_OF_CONDUCT.md).

## Sign off your commits

We use the [Developer Certificate of Origin](https://developercertificate.org), not a CLA. Signing off
says you have the right to submit the work under this project's license, Apache-2.0. Every commit in
a pull request needs one, and the DCO check on each pull request looks for it.

Add a `Signed-off-by` line with your real name and email using `-s`:

```bash
git commit -s -m "fix(slo): a short description"
```

Forgot? Fix the last commit with `git commit --amend -s`, or a whole branch with
`git rebase --signoff main`.

## Run it

You need Docker with Compose v2.20 or newer, Python 3.12 and Node.js 20.

**The whole stack,** rebuilt from your checkout:

```bash
docker compose --profile demo up -d --build
```

The README's [Quickstart](README.md#quickstart) says how to sign in.

**The frontend on its own,** with hot reload on port 5173. It proxies API calls to port 8000, where
the stack's backend is listening:

```bash
cd frontend
npm ci
npm run dev
```

**The backend outside Docker.** `docker-compose.dev.yml` publishes the stores on their usual ports. The
store passwords are generated: [SECURITY.md](SECURITY.md#store-passwords) says how to read them.

```bash
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d postgres redis clickhouse

cd backend
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
pip install -e .
export DATABASE_URL=postgresql://agenttel:<postgres-password>@localhost:5432/agenttel
export REDIS_URL=redis://:<redis-password>@localhost:6379/0
uvicorn agenttel_server.main:app --reload --port 8000
```

Outside Docker, telemetry goes to Postgres unless you set `TELEMETRY_STORE=clickhouse` and
`CLICKHOUSE_ADMIN_PASSWORD`, which is the generated ClickHouse password
([SECURITY.md](SECURITY.md#store-passwords) says how to read it). `CLICKHOUSE_URL` defaults to
`http://localhost:8123`, where `docker-compose.dev.yml` publishes ClickHouse. This one process runs
every role (`AGENTTEL_ROLE=all`), so it also takes OTLP, on port 8000. In Docker Compose the backend
runs as `api,worker` and the `ingest` service takes OTLP on 4318.

**Adding or bumping a backend dependency.** `backend/requirements.txt` and
`backend/requirements-dev.txt` are locks: every package pinned, with the hashes pip checks. Edit
`requirements.in` (what the backend needs to run) or `requirements-dev.in` (test and lint tools), then
compile the locks again from the repository root:

```bash
docker build --no-cache -f backend/lock.Dockerfile -o backend backend
```

Versions already locked stay while they still fit. To move a package on, add
`--build-arg UPGRADE="--upgrade-package <name>"`. A pin in `requirements-dev.in` also holds back
the runtime packages it needs: `pytest-httpx==0.36.2` takes httpx 0.28 only, so httpx moves once
that pin allows it. Commit the `.in` file and both locks together.

## Test it

Before you push, run the same backend checks as CI:

```bash
scripts/ci-local.sh HEAD core
```

It runs ruff, the import rules and the tests on Linux with Python 3.12, on a clean export of the
commit, so a Mac on another Python can't hide a failure. With
[gitleaks](https://github.com/gitleaks/gitleaks) installed, it also runs CI's secret scan over the
commit's history, which fails on anything shaped like a credential that `.gitleaks.toml` doesn't
clear. It only touches containers it creates, and the tests have no way off the machine. It needs
these images already pulled:

```bash
docker pull python:3.12-slim
docker pull postgres:16.13-alpine
docker pull redis:7-alpine
docker pull clickhouse/clickhouse-server:26.8.32.14
```

To run the checks one at a time, from `backend/`:

```bash
ruff check agenttel_server/ tests/
lint-imports
pytest tests/ -q --timeout=30 -m "not eval and not golden"
```

Without a `DATABASE_URL` whose database name contains `test`, the tests start their own Postgres in
Docker. They never use any other database.

For the frontend, from `frontend/`:

```bash
npm run typecheck
npm run lint
npm test
npm run build
```

Tests marked `eval` call a real LLM and cost money, so they stay out of the normal run. One of the SLO
agent's eval scenarios also runs offline in the normal run, against a scripted model
(`backend/tests/evals/test_slo_eval_replay.py`).

## Keep to the rules of the code

- **Import rules** are enforced by `lint-imports` (`backend/.importlinter`): `api` over `agents` over
  `platform` over `models`, and agents never import each other.
- **Telemetry** goes through the `TelemetryStore` interface, not straight into Postgres tables. A new
  store method gets a test in `backend/tests/telemetry_store/`.
- **Agent actions** go through the policy engine and are recorded in the audit log.
- **Every query** is scoped to its tenant.
- **Frontend** code uses TypeScript strict mode, TanStack Query for API data and Tailwind for styles.

## Send a pull request

- Branch from `main`, and keep each commit to one change. Commit subjects look like
  `fix(slo): the Modify Target dialog saves`.
- Add a test for what you changed.
- Add a line to `CHANGELOG.md` under `[Unreleased]` if someone using AgentTel would notice the change.
- Say only what's true of what runs: in docs, in the README and in your PR description.
- Fill in the pull request template. CI has to pass before review.
