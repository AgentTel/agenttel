import type { AgentInfo } from '../api/client'

/**
 * Derive the 4 universal metrics for AgentMetricCards from an AgentInfo object.
 */
export function deriveAgentMetrics(agent: AgentInfo) {
  const now = new Date()
  const startOfDay = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime()

  const actions = agent.recent_actions ?? []
  const actionsToday = actions.filter(a => {
    const ts = new Date(a.created_at).getTime()
    return ts >= startOfDay
  }).length

  const executed = actions.filter(a => a.status === 'executed').length
  const failed = actions.filter(a => a.status === 'failed').length
  const total = executed + failed
  // Execution-success rate (renamed from "accuracy" in #66) — fraction of
  // recent actions whose act() returned without raising. Liveness signal only.
  const executionSuccess = total > 0 ? Math.round((executed / total) * 100) : null

  return {
    actionsToday,
    executionSuccessPercent: executionSuccess,
    lastRun: agent.last_run,
    loopIntervalSeconds: agent.config.loop_interval_seconds,
  }
}
