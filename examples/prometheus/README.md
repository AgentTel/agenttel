# Alerting on AgentTel's agents from Prometheus

AgentTel watches its own agents. When an agent's cycles keep failing for a tenant, its breaker pauses it
and tells a person. When an agent stops finishing cycles at all (`AGENT_DEADMAN_INTERVALS`, 3 of its
intervals by default), AgentTel tells a person in the app and on every channel that's on.

Neither can help when the whole server is down. `agenttel-agents.rules.yml` alerts from outside it:

| Alert | Fires when |
|---|---|
| `AgentTelAgentNotFinishingCycles` | No cycle of an agent has worked, for any tenant, for 5 minutes (held 2 minutes) |
| `AgentTelAgentMetricsMissing` | Prometheus has had no agent metrics for 5 minutes: the backend is down or out of reach |

Both read `agenttel_agent_last_success_timestamp_seconds`: per agent, when a cycle of it last worked
for any tenant, in Unix seconds. It is 0 until one has. The backend serves it on `GET /metrics`, port 8000.
Compose binds that port to loopback, so run Prometheus on the same host or on the compose network.

## Use it

Scrape the backend and load the rules:

```yaml
# prometheus.yml
rule_files:
  - agenttel-agents.rules.yml

scrape_configs:
  - job_name: agenttel-backend
    static_configs:
      - targets: ["localhost:8000"]
```

Five minutes is 3 of the default 30-second cycle intervals plus room for a slow cycle and the scrape. If
your agents run less often (an agent's `loop_interval_seconds`), raise it to about 3 of your longest
interval plus a minute.

Check the rules and run their tests with `promtool`:

```bash
promtool check rules agenttel-agents.rules.yml
promtool test rules agenttel-agents.rules.test.yml
```

## Other agent metrics

Per agent, with no tenant labels:

- `agenttel_agent_consecutive_failures`: its most failed cycles in a row, over its tenants
- `agenttel_agent_tenants_paused`: tenants its breaker has paused it for
- `agenttel_agent_tenants_silent`: tenants it has had no cycle work for, for `AGENT_DEADMAN_INTERVALS` of its intervals
- `agenttel_agent_cycles_total{outcome}`: cycles by how they ended: `ok`, `llm_fallback`, `budget_exhausted`, `refused` or `error`
- `agenttel_agent_cycle_seconds`: how long its cycles take
- `agenttel_agent_phase_seconds{phase}`: how long each phase of its cycles takes: `observe`, `reason`, `decide`, `act` or `learn`
- `agenttel_agent_cycle_lag_seconds`: how long after its interval was up a scheduled cycle started
- `agenttel_agent_cycles_over_interval_total`: its scheduled cycles that took longer than their interval
- `agenttel_agent_llm_fallbacks_total{reason}`: LLM calls its rules answered in place of: `error`, `invalid_reply` or `budget`
- `agenttel_agent_approvals_pending`: its requests waiting for a person
