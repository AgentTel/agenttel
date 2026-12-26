import { describe, expect, it } from 'vitest'
import { isAvailabilityWait, isLatencyWait, isProposalWait, waitDetail, type AuditEntryInfo } from '../client'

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

// The backend's audit_facts.is_availability_wait: a skip_slo_proposal with requests_so_far in its input.
describe('an availability wait', () => {
  const detail =
    "2.1% of its requests fail so far (31 of 1,480). That's under 99.5%, so the agent sets a target it can keep only once it has about 14,000 requests at that rate, or 24 hours with requests if that comes first."

  it('is a skipped proposal with requests_so_far in its input, and a wait like a latency one', () => {
    const wait = entry('skip_slo_proposal', { slo_type: 'availability', requests_so_far: 1480, detail })
    expect(isAvailabilityWait(wait)).toBe(true)
    expect(isLatencyWait(wait)).toBe(false)
    expect(isProposalWait(wait)).toBe(true)
    expect(isAvailabilityWait(entry('skip_slo_proposal', { slo_type: 'availability', target: 0.99 }))).toBe(false)
    expect(isAvailabilityWait(entry('propose_slo', { requests_so_far: 1480 }))).toBe(false)
  })

  it("says what it waits for in the agent's words", () => {
    expect(waitDetail(entry('skip_slo_proposal', { slo_type: 'availability', requests_so_far: 1480, detail }))).toBe(detail)
    expect(waitDetail(entry('skip_slo_proposal', { slo_type: 'availability', requests_so_far: 1480 }))).toBeNull()
  })
})

describe('what a latency wait waits for', () => {
  it('counts its hours with requests against the 5 it needs', () => {
    const said = (hourly_readings: number) => waitDetail(entry('skip_slo_proposal', { slo_type: 'latency', hourly_readings }))
    expect(said(1)).toBe('It has 1 hour with requests. A latency SLO waits for 5, to tell its normal p99 from a slow start.')
    expect(said(3)).toBe('It has 3 hours with requests. A latency SLO waits for 5, to tell its normal p99 from a slow start.')
    expect(said(0)).toBe('It has no hours with requests yet. A latency SLO waits for 5, to tell its normal p99 from a slow start.')
  })

  it('says nothing for a row that is no wait', () => {
    expect(waitDetail(entry('skip_slo_proposal', { slo_type: 'latency', target: 200 }))).toBeNull()
    expect(waitDetail(entry('propose_slo', { slo_type: 'availability' }))).toBeNull()
  })
})
