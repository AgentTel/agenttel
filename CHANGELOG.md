# Changelog

All notable changes to AgentTel are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Changed
- **MCP tools have one name each, and say whether they change anything.** `tools/list` names each tool with
  its agent's namespace plus its own name, such as `slo_get_budget_status` and `error_budget_get_budget_status`
  (before, both were `get_budget_status`), or `ext_<server>_<tool>` for an external server's tools. Each tool
  carries `readOnlyHint` and `destructiveHint` from its side effects. `tools/call` takes that name or
  `agent_id/tool`; a tool's bare name is no longer found. A server whose tools would share a name doesn't start.

### Added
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
- **Cards say who wrote their words.** SLO proposals and approval requests keep `worded_by`: `rules` when the
  agent's own code wrote the text (also when an LLM call failed), `model` when the LLM worded what the rules
  decided. Their cards show "written by its rules" or "written by the LLM". An SLO proposal the model worded no
  longer loses that once it's saved. Alembic revision 024 adds the column.
- **One shape for what an agent checked.** `Evidence` (`models/explanation.py`) holds the facts an agent
  checked, each measured or worked out, and what it couldn't see. Its status follows from them: `ok`,
  `inconclusive` when there was no data, `cant_check` when something couldn't be read. No data is never a 0.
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

### Fixed
- **A key an agent marks while its memory is being saved is no longer lost.** The save used to clear every mark once it
  finished, so a key changed during the write wasn't stored. The next save now writes it.

### Security
- **The frontend's build and test tools are on their patched releases.** Vite goes to 6.4.6 and PostCSS to 8.5.35, which
  fixes, among others, remote code execution through a dev server exposed with `--host`. Build- and test-only packages
  they pull in move to their fixed releases too: `cross-spawn`, `js-yaml`, `brace-expansion`, `picomatch`,
  `postcss-selector-parser`, `nanoid`, `source-map-js`, `ws`, `form-data`, `flatted`, `@babel/core`, `browserslist`,
  `baseline-browser-mapping` and `@humanfs/node`. `typescript-eslint` stays at 8.56.1. None of these ship in the built
  app, and no package the app ships changes.
- **The frontend's tests run on Vitest 4.** `vitest` and `@vitest/coverage-v8` go to 4.1.12, which fixes a file read
  through the Vitest UI server, a file read through a mock's redirect and code injection through mock registration.
  Vitest 4 runs its own workers, so `tinypool` and its prototype-pollution bugs are gone, and `@vitest/coverage-v8` 4 no
  longer pulls in `test-exclude` and `glob` with their older `minimatch`. Vite stays on 6 and Node 20 is still
  supported. Tests that spied on `focus()` again while a spy was already on it now read that spy's calls, as `vi.spyOn`
  on a mock returns the same mock in Vitest 4. The `minimatch` 10 under `typescript-eslint` 8.56.1 has the same two
  `minimatch` bugs and stays until `typescript-eslint` moves to `minimatch` 11.
