# Changelog

All notable changes to AgentTel are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Changed
- **A burn alert says when it will clear, and its resolve says when it did.** An alert ends with the time
  it clears by if the burn stops now, worked out from every alert window its SLO is over. A resolve gives the time the
  alert cleared, and whether another alert can follow. The bell and every channel show it.
  The alert-text checklist (`tests/alert_text.md`) asks for a likely cause only when there is one.
- **MCP tools have one name each, and say whether they change anything.** `tools/list` names each tool with
  its agent's namespace plus its own name, such as `slo_get_budget_status` and `error_budget_get_budget_status`
  (before, both were `get_budget_status`), or `ext_<server>_<tool>` for an external server's tools. Each tool
  carries `readOnlyHint` and `destructiveHint` from its side effects. `tools/call` takes that name or
  `agent_id/tool`; a tool's bare name is no longer found. A server whose tools would share a name doesn't start.
- **A service's Kubernetes and container metrics are stored as Kubernetes data, and still read as its metrics.** A
  gauge or sum named `k8s.*` or `container.*` on a resource that names a Kubernetes object is stored as a Kubernetes metric
  point even when the resource has a `service.name`, as the Collector's k8sattributes processor gives one to the pod
  and container metrics of its k8s_cluster and kubeletstats receivers. They used to be stored only as metrics of that
  service. A histogram so named is still the service's: Kubernetes metric points keep none. The service's metric series
  (`GET /api/metrics/{service}/timeseries`) and its latest metric values read them from the Kubernetes metric points, beside
  the service's own points. Points stored before stay where they are.
- **A Kubernetes Event's message text is no longer stored in its log.** A log from the Collector's k8s_events
  receiver, whose body is the Event's message, is stored with an empty body, and its reason, count and other
  attributes are kept. A k8sobjects receiver's Event is stored without its `message` and `note`. That text can hold
  anything a probe or a controller prints, image and secret names among it. Logs stored before keep theirs.
- **Agent evals run 3 trials per case, and can run weekly and on agent changes once there's a cap.** Each
  case runs `EVAL_TRIALS` times (3 by default) and must meet the bar of its kind: gate, delivery,
  data-sufficiency, tenant and leak cases pass every trial (pass^k); wording cases one of them (pass@k). The
  workflow runs weekly and on pull requests that change the built-in agents, their reply schemas, the LLM
  providers or the evals, but only once the repository has an `LLM_API_KEY` secret and an
  `EVAL_RUN_CAP_USD` variable, the most one run may spend; without them these runs skip, with a notice. A
  manual or `run-evals` run needs only the key. A run stops at its cap, and a red weekly run opens a "Weekly
  agent evals failing" issue.

### Added
- **A load harness shaped like a fleet.** `scripts/loadtest/` sends OTLP/HTTP from a set number of services, each
  with its own operations, request rate, errors, latency and calls to other services, with head sampling that writes
  the `th` threshold, straight to ingest or through an OpenTelemetry Collector gateway. `run.sh` runs one step on
  the compose stack and records ingest, store, agent and container figures; `fleet summarize` reads them.
  `scripts/loadtest/README.md` says how to run it, how to read what it records and what a published result must
  state.
- **Each agent cycle's phases, and how late it started, are measured.** `/metrics` gains
  `agenttel_agent_phase_seconds` (each agent's observe, reason, decide, act and learn time, over every tenant's
  cycles), `agenttel_agent_cycle_lag_seconds` (how long after its interval was up a scheduled cycle started) and
  `agenttel_agent_cycles_over_interval_total` (scheduled cycles that took longer than their interval). A cycle that
  takes longer than its interval also writes a warning that names the agent, the tenant, its duration and its
  interval. No metric has a tenant label.
- **An alert history.** Each change of an alert (fired, updated or cleared) is one row in the new `alert_history`
  table (Alembic revision 029), with the agent that raised it as its `source`. Writing the same change of the same
  alert for the same channel again changes nothing, so a restart or a clear that runs twice leaves one row. The SLO
  agent records each burn-rate alert's fire and clear, per SLO and severity. An agent plugin records its own with
  `storage.record_alert_change` and reads them with `storage.list_alert_history`. Rows are kept for 90 days
  (`RETENTION_ALERT_HISTORY_DAYS`; 0 keeps them forever). `ControlPlaneRetention` has a new required field,
  `alert_history_days`: a plugin's tenant retention that copies the limits it's given keeps working, and one that
  builds its own now gives it.
- **Alert events, for a channel type that keeps an alert open until it ends.** A dispatcher that sets
  `takes_events` is sent alert events (`platform/alert_events.py`) in place of the words: a trigger when a
  critical or high burn alert fires, one per service, so two SLOs burning on one service are one alert and high
  turning critical updates it, and a resolve when the last burn alert on that service clears. The key it gets is a
  SHA-256, with nothing of the tenant in it. It gets nothing else: no request for approval and no notice, from a
  built-in agent or an agent plugin. PagerDuty is the first channel type of this kind.
- **PagerDuty, for burn-rate alerts.** A PagerDuty channel takes an Events API v2 integration key and the
  service's region, US or EU. It gets burn-rate alerts and nothing else: a critical or high alert triggers a
  PagerDuty alert, and the clear that leaves no burn alert open on the service resolves it. One outage is one
  PagerDuty alert, whatever SLOs burn on the service: a high alert that turns critical goes to the same one, and a
  burn that comes back after its clear opens a new one. A medium alert isn't sent. Approval requests, freezes and
  every other message never go to PagerDuty. Give each AgentTel install a PagerDuty integration of its own: two that
  share a key would close each other's alerts for a service they both watch. A new key or region, or removing the
  channel, resolves what the old key has open.
  The alert's key there is a hash, so no tenant name reaches PagerDuty, and the integration key is kept like
  the other channel secrets, shown only as its last four. A miss is sent again as on the other channels, and a 429
  is tried again after 30 s and 60 s. Test sends a test alert and then its resolve, so the service shows one alert,
  already resolved. Depending on the service's urgency rules, it can notify whoever is on call. Each request to
  PagerDuty is a CLIENT span (its event action, status, retry and `error.type`, never the key or the tenant), and
  `agenttel_channel_sends_total{channel_type, outcome}` and `agenttel_channel_last_success_timestamp_seconds` count
  every channel's sends, Tests left out.
- **The open burn alerts read from storage carry their wait.** Each one `read_open_burn_alerts` gives has
  `quiet_seconds`, the measured quiet time it has counted toward its clear, None while no wait has started.
- **An SLO's budget as it stood at a moment.** `platform/slo/moment.budget_at` reads an SLO's budget over its
  window ending at a given time, measured as GET /budget measures it: the window's whole hours, then the minutes of
  the hour the moment falls in, so nothing after the moment counts, with correction windows removed (or only those
  added by then). A window with no requests is No data, never a full budget, and a moment inside an hour whose
  minutes the store no longer keeps has no figure. `peak_burn` gives the highest burn over any hour of a span,
  leaving out hours with fewer than 5 bad requests, as a burn alert does. Both read every telemetry store the same
  way, and an agent plugin can use them; no built-in agent needs them yet.
- **A conformance suite for agent plugins.** `tests/telemetry_store/conformance/` runs on every plugin the
  server loads, on each telemetry store: a quiet route pages nobody, no data is never shown as 0, an alert reaches
  the bell and each channel once and after a restart, an action past its cap never runs, its routes show a tenant
  nothing of another's, and its budget maths read an SLO's objective, never its target. AGENTS.md says how to run
  it on an installed plugin.
- **A link can open Create SLO filled in.** `/slos?create=1&service=<s>&operation=<o>` opens Create SLO
  with that service and operation, for someone who may write. A value the lists don't offer is dropped.
  Closing it takes `create` and `operation` out of the address.
- **An agent can try a rate-limited action again once the cap's window has passed.** A plugin's agent calls
  `platform/retry.py` after the gate returns. An action refused for good is never tried again. One that failed is
  tried after 1, 2, 4… cycles, at most 30 minutes apart. When a rate limit has refused an action for 24 hours, a
  person is told once, in the app. No built-in agent uses it yet.
- **Alert rules keep when a silence ends, a for-duration and a clear threshold.** `alert_rules` gains
  `silenced_until`, `for_minutes` (default 0) and `clear_threshold` (revision 027). A rule saved before
  fires at once and clears at its threshold, as it did, and one already silenced has a silence with no end.
- **AgentTel traces its own agents.** With `SELF_TELEMETRY_OTLP_ENDPOINT` set to an OTLP/HTTP traces URL,
  each agent cycle is one `invoke_workflow {agent}` span, following the OpenTelemetry GenAI conventions. Under
  it are a span for each step (observe, reason, decide, act, learn), a `chat {model}` span for each LLM call,
  with its token counts, and an `execute_tool {tool}` span for each tool call. A failure sets `error.type`. No
  prompt, reply or error message goes into a span. Unset, nothing is made and it costs nothing. The spans go to
  their own exporter, never into a tenant's telemetry.
- **Every row an agent cycle writes carries that cycle's id.** Its audit entries, approval requests and LLM
  usage rows all carry it, so they can be joined, and the trace has it as `agenttel.cycle.id`. A request a
  person approves later keeps the asking cycle's id on its decision and on the run it makes.
  `GET /api/audit?cycle=` lists one cycle's entries. Alembic revision 028 adds the column.
- **Each cycle ends with one of five outcomes.** They are `ok`, `llm_fallback` (the rules answered where the
  LLM didn't), `budget_exhausted`, `refused` or `error`, counted in `agenttel_agent_cycles_total`. New
  Prometheus metrics, per agent:
  - `agenttel_agent_cycle_seconds`
  - `agenttel_agent_llm_fallbacks_total`, by reason: `error`, `invalid_reply` or `budget`
  - `agenttel_agent_approvals_pending`
  - `agenttel_agent_tenants_silent`
- **A person is told when an agent goes quiet.** An agent running for a tenant that has had no cycle work
  for `AGENT_DEADMAN_INTERVALS` of its cycle intervals (3 by default; 0 turns it off) is reported once, in the
  app and on every channel that's on. The app says when it works again. This catches a cycle that never ends,
  or a scheduler that never reaches the agent, which a failing cycle's pause can't see. An agent its breaker
  paused isn't reported twice. `examples/prometheus/` has Prometheus rules that alert from outside, on
  `agenttel_agent_last_success_timestamp_seconds`, when the whole server is down.
- **Cards say who wrote their words.** SLO proposals and approval requests keep `worded_by`: `rules` when the
  agent's own code wrote the text (also when an LLM call failed), `model` when the LLM worded what the rules
  decided. Their cards show "written by its rules" or "written by the LLM". An SLO proposal the model worded no
  longer loses that once it's saved. Alembic revision 024 adds the column.
- **One shape for what an agent checked.** `Evidence` (`models/explanation.py`) holds the facts an agent
  checked, each measured or worked out, and what it couldn't see. Its status follows from them: `ok`,
  `inconclusive` when there was no data, `cant_check` when something couldn't be read. No data is never a 0.
- **The evals report pass@k and pass^k** (one of k trials passed; all k did) per case and suite, with each
  case's kind and whether it met its bar, in the run summary and in `tests/evals/results/trials.json`.
- **Eval judges grade one dimension per call** and answer pass, fail or unknown, with a reason. Unknown is
  reported on its own and never counts as a pass. The Error Budget eval now judges whether the words argue
  against the decision they explain, and whether they blame a deploy nothing shows. Labelled cases in
  `tests/evals/judge_labels/` calibrate a judge (there are none yet).
- **A plugin agent's `service_findings` may be `async`.** It can then read storage for its findings in
  `GET /api/agents/insights`. One written as a plain `def` keeps working, and `AGENT_API_VERSION` stays 1.
- **Storage can add one row to an incident's timeline, and change an incident's state only if it hasn't
  moved.** `append_incident_event` writes one timeline row, and only for the tenant's own incident.
  `update_incident_state` changes the status, severity, resolved time, context or SLO impact only while
  the status is still the one the caller read; with `raise_severity_only`, also only while that raises
  the severity.
- **A demo outage you start by hand.**
  `docker compose --profile demo exec traffic-generator sh -c 'kill -USR1 1'` makes every `accounts`
  `GET /me` request of the demo traffic fail for 5 minutes, and with it each `storefront` or `checkout`
  request whose `GET /me` call failed. Its failures count against SLOs and proposals like any others.
  Until you start one, the demo traffic is as before.
- **A burn-rate alert now clears, and says so.** Once an SLO's burn stops, its alert clears and a resolve message
  ("POST /pay on checkout has stopped burning its availability budget (99.9%)") goes where the alert went: the bell, and
  for a critical or high alert every channel that's on. A channel that misses it is sent it again on later cycles
  until it has it, the alert it ended fires again, or a day has passed; one that has it isn't sent a second copy, also
  after a restart. Each severity's alert is paged and resolved on its own: critical clearing while high still burns
  leaves high's page owed to a channel that missed it, and a medium alert opening after critical's clear leaves
  critical's resolve owed. An alert clears only after its rows have been measured under their threshold for its short window
  (critical 5 minutes, high 30 minutes, medium 2 hours), so a burn that comes and goes doesn't page and clear over
  and over; a burn that comes back after its clear is a new alert. A row over its threshold on too few bad requests
  to fire counts as under it, so on a quiet route 1 bad request in 10 doesn't hold an alert open. A window with no
  requests neither clears an alert nor counts toward its wait. Removing an SLO clears its alerts at once. The clear is one row in the audit
  log ("Cleared a burn-rate alert"), shown in the SLO's drill-down and counted in the report.
- **Two events for plugins: `slo.burn_alert_fired` and `slo.burn_cleared`.** The SLO agent publishes one per SLO
  and severity when a burn-rate alert opens and when it clears, with the SLO, the windows and burn rates and when it
  first fired. Their `dedup_key` is one per outage, `<tenant>:<service>` (`outage_key`): every burn alert on a
  service shares it, so availability and latency burning on checkout are one outage, and a high alert that becomes
  critical keeps its key. The cleared event that leaves nothing open on its service has `ends_outage` true. An
  alert raised again while its burn goes on publishes nothing more; its audit row carries the time it first fired,
  and a cleared alert doesn't fire again until its SLO burns again. `platform/slo/burn_events.py` has their fields,
  `read_open_burn_alerts` (each alert open now, with its outage key, SLO, service, operation, type, severity and
  when it fired) and `burn_alert_clears` (when each one last cleared), both read from storage for a plugin that
  missed an event or restarted. A plugin agent's reactive action gets every one of them: unlike other reactive
  events, they aren't limited to one a service every 5 minutes, so the one that ends an outage is never held back.
- **An agent plugin can add sections to its own agent page.** A frontend extension's `agentSections` names the
  agent, the section's tab, where it goes (after Overview, Decisions or Activity) and an optional count. Only that
  agent's page shows them, its own page or the generic one. A page may leave out Overview, and give the status line
  its own last check. `agentDetailTabs` still adds a tab to every agent's page.
- **Kubernetes metrics from the OpenTelemetry Collector are kept.** Gauge and sum points on a resource that names a
  Kubernetes object (a pod, container, node, workload or namespace), as the Collector's k8s_cluster and kubeletstats
  receivers send them, are stored as Kubernetes metric points: those named `k8s.*` or `container.*` whether or not the
  resource has a `service.name`, and any other when it has none. The metric name and attributes are as sent, and a
  cumulative counter is stored as its increase since the previous point. A `k8s.pod.*` metric is its pod's, even on a
  resource that also names one of its containers. A point keeps its resource's `service.name`, and that service's
  metric series and latest values read it. `TelemetryStore.k8s_metric_values` reads each series over a range, its
  count, first, last, lowest, highest and total, on every store (Alembic revision 030, ClickHouse migration 0006).
  Nothing in the UI reads them.
- **Kubernetes events are kept as events too.** A log that carries a Kubernetes Event, from the Collector's k8sobjects
  or k8s_events receiver, is stored as a log and also as an event about its object: its reason, type and count, and
  when it first happened, not its message text. `TelemetryStore.k8s_events` reads each event's newest observation,
  with the earliest first time among its observations (Alembic revision 031, ClickHouse migration 0007).
- **The telemetry store reads which Kubernetes workloads each service's spans came from**, by the namespace and owner
  workload the k8sattributes processor puts on a span's resource (`TelemetryStore.service_workloads`; ClickHouse keeps
  it in a table a materialized view fills as spans arrive, migration 0008).
- **The telemetry store reads a Kubernetes workload's pods, events and series over time.**
  `TelemetryStore.k8s_pod_workloads` gives each pod its workload, ReplicaSet and uid, from its metric points; a pod
  whose points name only its ReplicaSet belongs to that ReplicaSet's Deployment when the names Kubernetes gives them
  say so, the Deployment's own data is there and no data sent says otherwise. `TelemetryStore.k8s_workload_events`
  reads the events about a workload, its ReplicaSets and its pods, each event as `k8s_events` reads it.
  `TelemetryStore.k8s_metric_series` reads each Kubernetes series in buckets over a range, with each bucket's count, total,
  lowest, highest and last value, from the first bucket the store still holds whole. `TelemetryStore.service_clusters`
  gives the cluster of a service's spans that name none, by the pod's or the cluster's uid on the cluster's own
  metrics. Nothing in the UI reads them, and no table changes.
- **Kubernetes events keep which of Kubernetes' own fixed phrases their message held.** An Event's message text is
  still not stored. Before it is dropped, ingest looks in it for a closed list of phrases that Kubernetes' scheduler,
  kubelet, controllers and quota admission write, each under the reason they are written with (such as `Insufficient
  cpu` in a `FailedScheduling` event, `exceeded quota` in `FailedCreate` and `Back-off restarting failed container` in
  `BackOff`), and keeps a code for each one found (`detail_codes`, such as `insufficient_cpu`). Nothing else from the
  text is kept, and an event whose text holds none of them has none. `TelemetryStore.k8s_events` and
  `k8s_workload_events` return the codes of each event's newest observation (Alembic revision 032, ClickHouse
  migration 0009). Events stored before have none.

### Fixed
- **With split roles, a background task runs once, and a cancel holds.** An api process starting up reset every
  running task to pending, so the worker ran it again; now only the worker requeues, when it starts, the runs a
  stopped worker left behind, and a worker that stops hands its own runs back as pending. A cancel served by an api
  process used to be overwritten when the worker finished the run: the worker now stops a run whose task was
  cancelled, and records a result only while its task is still running. A task waiting for a free slot is started
  once, not once per poll.
- **An approved request whose run saved no outcome says "Outcome unknown", and is never run again.** Approving
  saves the decision, then runs the action. A process killed in between, a run cancelled part-way, or an outcome that
  failed to save left the request "Approved" for good, with no outcome, and nothing found it. Now a cancelled run is
  marked unknown at once, and the approval sweep marks the rest once they're older than
  `APPROVAL_OUTCOME_UNKNOWN_MINUTES` (10 by default), with an audit row and a live update. The API's
  `execution_status` can be `unknown`, and Decisions shows "Outcome unknown": "Approved, but AgentTel couldn't confirm
  the action ran. Check before asking again." The action may have happened, so nothing runs it a second time; the
  Error Budget agent may ask again to lift a freeze whose lift is unknown.
- **An audit row whose text holds a NUL or half a surrogate pair is saved.** Postgres holds neither, and a service or
  operation name comes from whoever sends telemetry, so an audit row naming such a service failed to save. One cleaner,
  `storable_text` in `platform/stored_text.py`, now prepares the text the audit log and notification history write: a
  NUL is dropped, half a surrogate pair becomes U+FFFD (a notification had `?` there), and a whole pair held as two code
  points becomes its character. An audit row's service and operation are cut to 256 characters, as ingest cuts names,
  and so is the audit log's service filter. An agent plugin that writes text to Postgres uses the same cleaner.
- **An SLO with fewer than 5 requests in its window reads No data.** It used to read healthy with a full budget on a
  few good requests, or a spent budget on one failure. Now it reads "too few requests to measure", with no budget
  figure and nothing that alerts, warns or freezes. Burn alerts already needed 5 bad requests; on an SLO with a 1- or
  2-day window and too few requests in it, the 72-hour row no longer fires either. An agent plugin can use the same
  floor, `platform/slo/windows.enough_requests`.
- **A budget warning that needs action reaches your channels.** A high or critical Error Budget warning now goes to
  Slack, email and webhooks as well as the bell. A channel that was on when it was raised, but down, is sent it
  again for up to a day while the warning still holds, also after a restart. A medium or low one stays in the bell.
- **A key an agent marks while its memory is being saved is no longer lost.** The save used to clear every mark once it
  finished, so a key changed during the write wasn't stored. The next save now writes it.
- **Cumulative OTLP counters and histograms read as what happened in each interval.** The OpenTelemetry SDKs send
  cumulative points by default. A cumulative counter used to be stored as the app's running total, and a cumulative
  request-duration histogram gave no request rate, latency or error rate. Each point is now the difference from the
  stream's previous one, a restart starts a new count, and delta points are stored as before. A stream's first point,
  and its first after an hour without one, is only a reference. Split ingest processes share this through Redis.
  Points stored before keep the meaning they were stored with. A sum or histogram with no aggregation temporality is
  now refused, reported as OTLP partial success.
- **A log's structured body is kept.** A log whose body is a map, a list, a number, a bool or bytes, such as each
  object the OpenTelemetry Collector's k8sobjects receiver sends, was stored with an empty body. It's now stored as
  JSON text, with its characters as sent and bytes as base64. A log's list, map and bytes attributes are kept, as a
  span's are. AgentTel's event and deploy markers are read only from a string body, so a marker inside a map or list
  starts nothing.
- **A log record with no time takes its observed time.** It used to take the time of ingest, so a batch resent by an
  exporter that sets only `observedTimeUnixNano` was stored twice.
- **A save can't change another tenant's row.** Notification channels, approvals, alert rules and error
  classifications are saved by an upsert on an id every tenant's rows share, and a save whose id was already another
  tenant's rewrote that tenant's row. Storage now updates only a row of the saving tenant. A save with another
  tenant's id writes nothing and raises `AnotherTenantsRowError` (`platform/storage/tenant_rows.py`), which reaches the
  client as a 500, as other storage errors do. SLOs, SLO proposals and incidents already kept to their own rows, but
  such a save wrote nothing without saying so; it raises now too, and an incident's timeline is left alone. An SLO
  budget, which has no tenant of its own, is refused for another tenant's SLO. The API never sends such an id: it
  makes new ids, and reads a row in the caller's tenant before saving it.

### Security
- **The frontend's lint tools are on `minimatch` 11.** `typescript-eslint` goes to 8.73.0, the first release whose
  parser takes `minimatch` 11, so the `minimatch` under it moves from 10.2.4 to 11.0.25. That fixes a denial of service
  through amplified glob parts and a `minimatch.escape()` whose output could match more or less than its input, and
  11.0.25 also fixes two later `minimatch` bugs that could use too much CPU or memory on some patterns. Only the lint
  tools change; nothing in the built app does.
- **The frontend's build and test tools are on their patched releases.** Vite goes to 6.4.6 and PostCSS to 8.5.35, which
  fixes, among others, remote code execution through a dev server exposed with `--host`. Build- and test-only packages
  they pull in move to their fixed releases too: `cross-spawn`, `js-yaml`, `brace-expansion`, `picomatch`,
  `postcss-selector-parser`, `nanoid`, `source-map-js`, `ws`, `form-data`, `flatted`, `@babel/core`, `browserslist`,
  `baseline-browser-mapping` and `@humanfs/node`. None of these ship in the built app, and no package the app ships
  changes.
- **The frontend's tests run on Vitest 4.** `vitest` and `@vitest/coverage-v8` go to 4.1.12, which fixes a file read
  through the Vitest UI server, a file read through a mock's redirect and code injection through mock registration.
  Vitest 4 runs its own workers, so `tinypool` and its prototype-pollution bugs are gone, and `@vitest/coverage-v8` 4 no
  longer pulls in `test-exclude` and `glob` with their older `minimatch`. Vite stays on 6 and Node 20 is still
  supported. Tests that spied on `focus()` again while a spy was already on it now read that spy's calls, as `vi.spyOn`
  on a mock returns the same mock in Vitest 4.
- **The frontend's runtime libraries are on patched releases.** react-router-dom and react-router 7.18.5, and ECharts
  6.1.0. The unused PDF export (`src/lib/exportPdf.ts`) and html2pdf.js are removed, which takes jsPDF, html2canvas,
  DOMPurify and fflate out of the frontend's dependencies; the Report's Save as PDF still opens the browser's print
  dialog.
- **Login tokens are signed and checked with PyJWT, in place of python-jose.** python-jose has an open advisory
  with no fixed release (GHSA-3qf3-8w2g-rqmx), and it brought in ecdsa, which has another (GHSA-wj6h-64fc-37mp);
  neither package is installed now, nor rsa, which only python-jose needed. Tokens are the same bytes as before,
  so a sign-in made before an upgrade keeps working, and one made after still works on a server rolled back. The
  checks are the same: HS256 alone, whatever a token's header names (never `none`), `exp` and `nbf` with no
  leeway, a future `iat` taken as before. `JWTError` from `agenttel_server.auth.jwt` is now PyJWT's error. PyJWT
  2.15.1 or later is required: every release before 2.15 has a published advisory.
- **A token signed with the server's key but naming no user is a 401, not a 500.** A login token with no `sub` was
  refused with an internal error on any signed-in route, `/api/auth/ws-ticket` included. It now gets the same 401
  as any other refused token.
- **The backend installs OpenTelemetry 1.45.3.** The OpenTelemetry API up to 1.45.1 takes quadratic time to parse
  a crafted `traceparent` (GHSA-mf5v-w3w3-f6cg), and the locks pinned 1.45.1. The backend's code doesn't use it,
  since its own middleware reads `traceparent`, but anthropic and fastapi install it. Both locks now pin the API
  and `opentelemetry-proto` at 1.45.3, the dev lock's SDK and OTLP exporter move with them, and so does the demo
  traffic generator. `requirements.in` and `pyproject.toml` require the API at 1.45.2 or later.
