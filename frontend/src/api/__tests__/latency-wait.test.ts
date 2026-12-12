import { describe, expect, it } from 'vitest'
import { isLatencyWait, type AuditEntryInfo } from '../client'

// The backend's audit_facts.is_latency_wait: the SLO agent's skip_slo_proposal with hourly_readings in its input.
function entry(action_type: string, input_data?: Record<string, unknown>): AuditEntryInfo {
  return { id: 'e1', agent_id: 'slo-agent', action_type, description: '', status: 'skipped', timestamp: '2026-12-11T20:00:00Z', input_data }
}

describe('a latency wait', () => {
  it('is a skipped proposal with hourly_readings in its input, none so far too', () => {
    expect(isLatencyWait(entry('skip_slo_proposal', { slo_type: 'latency', hourly_readings: 0 }))).toBe(true)
    expect(isLatencyWait(entry('skip_slo_proposal', { slo_type: 'latency', hourly_readings: 3 }))).toBe(true)
  })

  it('is not a skip without them, another action with them, or a row with no input', () => {
    expect(isLatencyWait(entry('skip_slo_proposal', { slo_type: 'latency' }))).toBe(false)
    expect(isLatencyWait(entry('propose_slo', { slo_type: 'latency', hourly_readings: 5 }))).toBe(false)
    expect(isLatencyWait(entry('skip_slo_proposal'))).toBe(false)
  })
})
