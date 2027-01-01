# AgentTel: a guide for coding agents

AgentTel takes OpenTelemetry data over OTLP/HTTP and runs agents on it. Two are built in: the SLO agent
proposes and tracks SLOs, and the Error Budget agent watches each service's budget and asks a person before
recording a deploy freeze. The agents work from their own rules with no LLM key; a configured LLM adds
reasoning on top.

This file maps where things are, the rules the code keeps and how to check a change, pointing into the code.
Setup and sending a change are in [CONTRIBUTING.md](CONTRIBUTING.md); what users see is in [README.md](README.md).

## Layout

The backend is Python 3.12 and FastAPI. Backend paths here are relative to `backend/agenttel_server/`
unless they start with `backend/`.

| Path | What it holds |
|---|---|
| `main.py`, `config.py` | The app (middleware, routers, startup); every setting, from the environment (`backend/.env.example`) |
| `plugins.py` | How agents plug in: `register(ctx)`, `BUILTIN_PLUGINS`, the `agenttel.plugins` entry point group |
| `api/` | One router per resource, mounted in `main.py`; response models in `api/schemas.py`, `api/response_models.py` and `api/insights_schemas.py` |
| `agents/base.py` | `BaseAgent`: the observe, reason, decide, act and learn cycle |
| `agents/slo/`, `agents/error_budget/` | The built-in agents, each with its own `agent.py`, `prompts.py`, `tools.py`, `actions.py`, `plugin.py` |
| `agents/custom/` | Agents built from JSON configuration files, loaded at startup |
| `agents/schemas.py`, `agents/llm_helpers.py` | The schemas LLM replies must fit, and `parse_and_validate` |
| `agents/runtime.py`, `registry.py`, `scheduler.py`, `memory.py`, `coordinator.py` | Injected services, lifecycle, loop timing, per-tenant memory, messages between agents |
| `platform/policy.py`, `actions.py`, `approval.py`, `audit.py` | The policy engine, the action gate, approvals by a person, the audit log |
| `platform/slo/` | SLO maths and reads: budgets, burn rates, alerts, charts, proposal evidence |
| `platform/telemetry_store/` | The `TelemetryStore` interface and its memory, Postgres and ClickHouse stores |
| `platform/telemetry/` | Ingest-side processing: discovery, error counts, baselines, streaming p99 sketches |
| `platform/storage/` | Postgres for everything that isn't telemetry, through `storage/repositories/` |
| `platform/llm/` | The `LLMProvider` interface (`base.py`) and one module per provider |
| `platform/bus/`, `platform/roles.py` | The message bus (in memory or Redis); process roles (`AGENTTEL_ROLE`) |
| `models/` | Shared Pydantic models and enums |
| `auth/`, `middleware/`, `ws/`, `mcp/` | Sign-in and roles, request middleware, the `/ws/events` socket, the MCP endpoint |
| `core/`, `data/`, `llm/` | Backward-compatible shims over `platform/`: new code imports from `platform/` |

Elsewhere: `backend/alembic/versions/` holds the Postgres migrations; `backend/tests/` the backend tests (test
paths below are relative to `backend/`), with the store contract suite in `tests/telemetry_store/`, the plugin
conformance suite in `tests/telemetry_store/conformance/` and agent evals in `tests/evals/`. `frontend/src/` is
React 18, TypeScript and Vite: `pages/` has a component per screen, routed in `App.tsx` and `routes.tsx`;
`components/` and `ui/` hold shared pieces (`ui/` has a gallery at `/dev/ui`, screenshot-tested from
`frontend/e2e/`); `api/client.ts` is the fetch wrapper; `hooks/` the TanStack Query hooks; `agents/slo/` and
`agents/error-budget/` each agent's screens, registered in `extensions/index.ts`. `docker-compose.yml` runs the
stack; `examples/traffic-generator/` sends the demo traffic. `scripts/loadtest/` is a load harness in Go: a
fleet-shaped OTLP/HTTP generator and the scripts that run one step of it on the compose stack (see its `README.md`).

## Rules the code keeps

- **Async throughout:** route handlers are `async def`, storage uses asyncpg, agent cycles are async.
- **Models:** shared types are Pydantic v2 models in `models/`, with enums for fixed sets of values. The frontend's
  types for them are in `frontend/src/api/client.ts`: change both together.
- **API:** a successful response is the envelope `{"data": ..., "error": null}` (`ApiResponse` in `api/schemas.py`;
  middleware adds `meta`). The user, roles and time ranges reach a route through FastAPI's `Depends()`.
- **Tenants:** every query is scoped to its tenant (`platform/context.py`), checked by `tests/test_tenant_isolation_sweep.py`.
- **Stored text:** text from telemetry, an agent or a person goes into Postgres through `storable_text`
  (`platform/stored_text.py`): a NUL is dropped and half a surrogate pair becomes U+FFFD, so a write never fails on what
  a name holds. A service or operation name goes through `storable_name`, which also cuts it as ingest does. The audit
  log and notification history write this way; never write a cleaner of your own (`tests/test_stored_text_guard.py`
  fails on one, in a plugin too).
- **Imports:** `lint-imports` (`backend/.importlinter`; no baseline, so fix the import rather than add an `ignore_imports`
  entry) enforces layering, `api` > `agents` > `platform` > `models`; agent packages never import each other (they talk
  through `agents/coordinator.py` and the bus); only the ClickHouse telemetry store imports the ClickHouse client.
- **Schema:** a Postgres change is an Alembic revision in `backend/alembic/versions/` plus the same change to
  `_PG_SCHEMA` in `platform/storage/postgres.py` (startup applies it), with `platform/storage/schema.py`
  kept matching. A ClickHouse change is a new numbered file in `platform/telemetry_store/clickhouse/migrations/`.
  A branch numbers its Alembic revision when it merges, after main's latest, so there is one head.
- **Alert history:** each change of an alert, `fired`, `updated` or `cleared`, is one row in `alert_history`
  (`storage.record_alert_change`), with the agent that raised it as its `source`; a notice of it on one channel can have
  a row of its own. Writing the same tenant, alert, change and channel again changes nothing and returns False, so a
  restart or a second run leaves one row. Rows go after `RETENTION_ALERT_HISTORY_DAYS` (90 by default). The SLO agent
  writes its burn alerts' fires and clears.
- **Actions:** every action an agent decides goes through one gate: `act()` calls `gate_action`
  (`platform/actions.py`), which checks the policy (`platform/policy.py`), waits for a person where it says so
  (`platform/approval.py`), runs the action and writes its one audit row (`platform/audit.py`); a tool call goes
  through `execute_or_propose` there. A type on no policy list is refused, and record-only records it as
  would-have: put a new one on a list (`register_action_policy` for a plugin, with its default caps).
  The gate holds at run time too (`platform/gate_scope.py`): from an agent's code, running an action, asking a person
  or writing an action's audit row outside it raises (outside production), so call the gate, never `execute()`,
  `run_action`, `create_request` or `log_action` for an action yourself. Mark each function that changes state
  for an action `@gate_only` (`platform/gate_scope.py`), a private helper a runner writes through included, which
  refuses it on entry outside the gate (`tests/test_action_gate_runtime.py` sweeps for one that isn't); a check run
  before policy (`before_policy=`, `before_ask=`) runs with the gate closed and returns what to write, never
  writing it. `tests/test_action_gate_guard.py` warns earlier, failing an `act()` that doesn't use the gate.
  An agent may try a rate-limited action again after the cap window, through `platform/retry.py`; never a denied one.
- **Policy outcomes:** only `AUTO_APPROVE` (`platform/policy.py`) runs an action at once. Record-only, deny and
  rate-limited never run it, and require-approval runs it only once a person approves. Every action type an agent
  can produce goes through `tests/test_record_only_sweep.py`, which fails on a new one until it's added there.
- **Alerts:** an agent tells a person through `send_alert` (`platform/notifications.py`) with an `OwedAlert`: the
  bell first, then, for critical and high, every channel the tenant has on, each with its own record that outlives
  a restart. It never picks channel types or calls `send()` itself, and its tests send through the real
  `send_alert` with a channel on, as `tests/test_alerts_reach_every_channel.py` does. A channel whose dispatcher
  sets `takes_events` keeps an alert open until it's told it ended: it gets only a burn alert's alert events
  (`platform/alert_events.py`), which the SLO agent alone builds, and never a notice or a request for approval
  (`tests/test_alert_events.py`; the conformance suite checks every plugin).
- **One outage, one alert:** the SLO agent alerts once per service per run, naming every SLO burning there
  (`burn_alert_notice` in `agents/slo/handlers.py`). An agent that reacts to a burn the SLO agent has alerted on
  links to that alert and sends no second one.
- **Events are hints:** an agent that reacts to another agent's event (`agents/coordinator.py`) also re-reads, each
  cycle, the state the event announced, as the Error Budget agent reads the SLOs from storage in `observe()`, so a
  missed event is caught up, never lost.
- **Breaker:** an agent whose cycles fail `AGENT_BREAKER_FAILURES` times in a row for a tenant pauses for that
  tenant, for a wait that grows, tells a person once and reads error on its page; one cycle that works ends it
  (`agents/breaker.py`). Don't restart an agent to clear it.
- **Cycles:** `run_cycle` gives each cycle a `cycle_id` (`platform/agent_cycle.py`) that the gate, the audit log,
  approvals, LLM usage and the alert history stamp on their rows (never pass it yourself), and one outcome
  (`CycleOutcome`: `ok`,
  `llm_fallback`, `budget_exhausted`, `refused`, `error`) on Prometheus by agent. The LLM layer,
  `parse_and_validate`, the budget check and the gate note theirs; code that drops the model's answer for its
  own on another path calls `note_llm_fallback(reason)`. With `SELF_TELEMETRY_OTLP_ENDPOINT` set the cycle is an
  `invoke_workflow` span with its steps, LLM calls and tool calls under it (`platform/self_telemetry.py`, the
  OpenTelemetry GenAI conventions, on a tracer of its own): no prompt or reply text goes in a span, and its
  `agenttel.*` keys are named there. An agent with no cycle work for `AGENT_DEADMAN_INTERVALS` of its intervals is
  told to a person once (`agents/deadman.py`); `examples/prometheus/` alerts from outside when the server is down.
- **MCP names:** over `POST /mcp` a tool is `mcp_tool_name(agent_id, tool)` (`models/capabilities.py`), its
  agent's namespace then its name, and inside the app it stays `(agent_id, name)`. Two tools with one MCP name
  stop the server at startup (`check_mcp_names`, `ToolNameClashError`); the `ext` namespace is external
  servers'. `tools/list` sends `readOnlyHint` and `destructiveHint` from `side_effects`, so set it truthfully.
- **Heuristics first:** each agent works its answer out in code and asks the LLM only where that adds
  something (see each agent's `reason()`). With no key, or a failed call, the code's answer stands.
- **Words and evidence** (`models/explanation.py`): set `worded_by` on each `AgentAction` a person will read,
  `WordedBy.MODEL` where an LLM's text went into it and `WordedBy.RULES` otherwise, a failed LLM call included;
  the gate carries it to the request and the card shows it with `ui/WordedBy.tsx`. Keep it out of `params`. What
  an agent checked is an `Evidence`: facts measured or worked out, and what it didn't see, which gives its status
  (`ok`, `inconclusive` for no data, `cant_check` for something unreadable). Build a share with `share_of`, so no
  data is inconclusive, never 0, and decide nothing on evidence that isn't `ok`.
- **LLM output:** prompts live beside their agent, in `agents/<name>/prompts.py`. The built-in agents check
  each LLM reply with `parse_and_validate` (`agents/llm_helpers.py`) against a schema in `agents/schemas.py`.
- **New agents** are plugins: a `plugin.py` with `register(ctx)` and `AGENT_API_VERSION`, listed in
  `BUILTIN_PLUGINS`. The plugin API is experimental (`plugins.py`). The conformance suite in
  `tests/telemetry_store/conformance/` runs on every plugin the server loads, so on the built-in ones in CI. For
  an installed one, install it into `backend/`'s environment and run `pytest tests/telemetry_store/conformance/`;
  a path parameter of its own needs a value seeded for the tenant sweep (`tests/test_tenant_isolation_sweep.py`).
  The suite's `__init__.py` says what it checks.
- **Telemetry** (spans, logs, metric points, SLI series, Kubernetes metric points and events) goes only through the `TelemetryStore` interface, never
  into tables. A new store method gets a test in `tests/telemetry_store/test_contract.py`, run on all three stores.
  Only SERVER, CONSUMER and unknown-kind spans decide that a key has entry spans. A service page's numbers
  (headline, charts, drill-downs) count by that rule, as its SLOs do; only a read that wants every span of
  a key passes `all_spans=True` (`platform/telemetry_store/series.py`). A key has requests only if its SLI read
  says so (`is_deciding_span` in `models/service.py`): a read with `all_spans=True` never decides that something
  gets requests or has stopped getting them. OTLP sums and histograms are stored as what happened in each point's
  interval: ingest turns cumulative points into deltas (`platform/telemetry/cumulative.py`), and a stream's first
  point is only its reference.
- **SLO maths** (budgets, burn rates, multiwindow alerts, charts) lives in `platform/slo/`, shared by both
  agents and the SLO API; burn and baseline history never live in agent memory. A window with fewer than 5
  requests (`windows.enough_requests`) is "No data" (`has_data` False on its budget): never treat it as a full
  budget or alert on it. What counts as bad is decided once, in `definition.sli_counts`; after that the maths
  reads `slo.objective`, never `slo.target`, which is in milliseconds for a latency SLO
  (`tests/test_slo_definition_guard.py`).
- **Alert text:** every alert an agent sends passes the checklist in `tests/alert_text.md`. It names its target,
  states the span its figures are measured over, gives the clear time with a zone, says what happens next and
  gives its likely cause when it has one. A test reads each message with `tests/alert_text.py`; a gap a message
  still has is a strict xfail that names it (`tests/test_alert_text_checklist.py`).
- **Enough data:** a burn alert fires only on enough bad requests (`MIN_LONG_BAD`, `MIN_SHORT_BAD` in
  `platform/slo/windows.py`) and a target is proposed only on enough data (the `PROPOSAL_MIN_*` values in
  `platform/benchmarks.py`). Nothing new an agent decides from telemetry (an alert, a freeze, a target) rests on
  fewer requests than these shared minimums; a new minimum is named in `platform/` beside them, not in an agent.
  A figure over less than its window says its span (`MEASURED_OVER` in `platform/slo/windows.py`); a missing
  figure is None, never 0.
- **Frontend** (`frontend/src/`): TypeScript strict mode, React Router, TanStack Query for server data, Tailwind
  for styles. No UI framework: shared pieces are in `ui/`, some on headless Radix primitives; charts use ECharts.
  Live updates come over `/ws/events` (`hooks/useWebSocket.ts`), which refreshes TanStack Query caches.
- **Tests:** every change comes with tests for what it changes. Tests marked `eval` call a real LLM and cost money,
  so `pytest` leaves them out by default: don't run them unless asked. Their offline replays
  (`tests/evals/*replay*`) run with the normal suite. An eval case runs `EVAL_TRIALS` times (3 by default) and
  reports pass@k and pass^k (`tests/evals/trials.py`). Give each scenario a `kind`: `gate`, `delivery`,
  `data_sufficiency`, `tenant` and `leak` cases must pass every trial, `wording` cases one, and a case with no
  kind is `gate`. Judges grade one `Dimension` per call and may answer unknown, which is never a pass
  (`tests/evals/judges.py`). A run stops at `EVAL_RUN_CAP_USD`.

## Check a change

CI runs these on every pull request; run the ones your change touches before you push.

```bash
# in backend/, with Python 3.12: pip install -r requirements.txt -r requirements-dev.txt
ruff check agenttel_server/ tests/
lint-imports
pytest tests/ -q --tb=short --timeout=30 -m "not eval and not golden"

# in frontend/, with Node.js 20: npm ci
npx tsc -b --noEmit
npm run lint
npm test
npm run build

# in scripts/loadtest/, with the Go version in its go.mod
test -z "$(gofmt -l .)"
go vet ./...
go test ./...
```

The backend tests start their own Postgres and ClickHouse in Docker unless pointed at test databases, and
never use any other. `scripts/ci-local.sh HEAD core` runs the backend job on Linux with Python 3.12 in Docker,
on a clean copy of the commit. CI also scans every commit and the tree for secrets with gitleaks
(`.gitleaks.toml`), compares the component gallery with its screenshots (`npm run test:screens`;
`npm run screens` runs it in CI's Playwright image), and builds the Docker images.

## Read more

[README.md](README.md) (quickstart, known limits), [CONTRIBUTING.md](CONTRIBUTING.md) (running it, sign-off,
commits, the changelog, pull requests), [SECURITY.md](SECURITY.md) (vulnerabilities, secrets, accounts) and
[ROADMAP.md](ROADMAP.md). Design notes, most with a diagram, open these modules: `plugins.py`, `agents/memory.py`,
`platform/{policy,actions,approval,roles}.py`, `platform/slo/{__init__,measure}.py`,
`platform/telemetry_store/__init__.py` and `platform/telemetry_store/clickhouse/migrate.py`.
