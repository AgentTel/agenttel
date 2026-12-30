# Changelog

All notable changes to AgentTel are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added
- **A plugin agent's `service_findings` may be `async`.** It can then read storage for its findings in
  `GET /api/agents/insights`. One written as a plain `def` keeps working, and `AGENT_API_VERSION` stays 1.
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
