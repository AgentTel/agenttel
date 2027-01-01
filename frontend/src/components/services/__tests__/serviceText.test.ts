import { describe, it, expect } from 'vitest'
import type { ServiceInfo, SloInfo } from '@/api/client'
import { healthBreakdown, serviceVerdict, worstSlo } from '../serviceText'

// Local times, so the dates and clocks in the words read the same in any time zone
const NOW = new Date(2026, 9, 29, 15, 30)

const service = (over: Partial<ServiceInfo> = {}): ServiceInfo => ({
  name: 'checkout',
  tier: 'critical',
  first_seen: '2026-10-22T01:05:00Z',
  last_seen: new Date(2026, 9, 29, 15, 29).toISOString(),
  status: 'healthy',
  requests_per_second: 38.2,
  error_rate: 0.0013,
  p99_ms: 520,
  ...over,
})

const slo = (over: Partial<SloInfo>): SloInfo => ({
  id: 'x',
  name: 'x',
  service_name: 'checkout',
  operation_name: 'POST /payments',
  slo_type: 'availability',
  target: 0.999,
  window_days: 30,
  budget_status: 'healthy',
  budget_remaining: 0.881,
  ...over,
})

describe('service verdict', () => {
  it('names the SLO that sets the status, and when its budget runs out', () => {
    const slos = [slo({ id: 'a', operation_name: 'POST /checkout' }), slo({ id: 'b', budget_status: 'at_risk', budget_remaining: 0.142, budget_exhaustion_hours: 16.2 })]
    expect(worstSlo(slos)?.id).toBe('b')
    expect(serviceVerdict(service({ status: 'at_risk' }), slos, 0, 'Last 1 hour', NOW)).toBe(
      'POST /payments availability is at risk: 14.2% of its budget is left, and at this rate it runs out in 16 h.',
    )
  })

  // Warming up with an alert firing, or by too few requests: spent, though not Breached
  it('says a spent budget is spent, not that it runs out in a minute', () => {
    const spent = (over: Partial<SloInfo> = {}) =>
      serviceVerdict(service({ status: 'at_risk' }), [slo({ budget_status: 'at_risk', budget_remaining: 0, budget_exhaustion_hours: 0, ...over })], 0, 'Last 1 hour', NOW)
    expect(spent({ budget_status_reason: 'alert_firing', budget_warming_up: true })).toBe('POST /payments availability is at risk: its budget is spent.')
    expect(spent({ slo_type: 'latency', target: 300 })).toBe('POST /payments latency is at risk: its budget is spent.')
    expect(spent({ budget_status_reason: 'low_traffic', budget_exhaustion_hours: null })).toBe(
      'POST /payments availability is at risk: its budget is spent, but by too few requests to act on.',
    )
  })

  it('keeps when a budget with some left runs out, and leaves it out with nothing to go by', () => {
    const left = (over: Partial<SloInfo>) =>
      serviceVerdict(service({ status: 'at_risk' }), [slo({ budget_status: 'at_risk', budget_remaining: 0.12, ...over })], 0, 'Last 1 hour', NOW)
    expect(left({ budget_exhaustion_hours: 3 })).toBe('POST /payments availability is at risk: 12.0% of its budget is left, and at this rate it runs out in 3 h.')
    expect(left({ budget_exhaustion_hours: null })).toBe('POST /payments availability is at risk: 12.0% of its budget is left.')
  })

  it("uses availability's sentences for latency, so the two kinds can't drift apart", () => {
    const one = (over: Partial<SloInfo>) => [slo({ slo_type: 'latency', target: 300, operation_name: 'GET /q', ...over })]
    expect(serviceVerdict(service({ status: 'breached' }), one({ budget_status: 'breached' }), 0, 'Last 1 hour', NOW)).toBe(
      'GET /q latency is breached: its error budget for the 30-day window is spent.',
    )
    expect(
      serviceVerdict(service({ status: 'at_risk' }), one({ budget_status: 'at_risk', budget_remaining: 0.12, budget_exhaustion_hours: 16 }), 0, 'Last 1 hour', NOW),
    ).toBe('GET /q latency is at risk: 12.0% of its budget is left, and at this rate it runs out in 16 h.')
    // A forecast rounds, as figures said roughly do
    expect(
      serviceVerdict(service({ status: 'at_risk' }), one({ budget_status: 'at_risk', budget_remaining: 0.12, budget_exhaustion_hours: 16.6 }), 0, 'Last 1 hour', NOW),
    ).toBe('GET /q latency is at risk: 12.0% of its budget is left, and at this rate it runs out in 17 h.')
    expect(serviceVerdict(service(), one({ budget_status: 'healthy', budget_remaining: 0.62 }), 0, 'Last 1 hour', NOW)).toBe(
      'Its one SLO is on target: GET /q latency has 62.0% of its budget left.',
    )
  })

  it('says a whole-service latency SLO needs an operation, not that nothing called it', () => {
    const slos = [slo({ slo_type: 'latency', operation_name: null, name: 'checkout latency', budget_status: 'no_data', unmeasurable_reason: 'needs_operation' })]
    expect(serviceVerdict(service({ status: 'no_data' }), slos, 0, 'Last 1 hour', NOW)).toMatch(/^checkout latency needs an operation, so it isn't measured\. Over the last 1 hour it served/)
  })

  it('never calls a service healthy without an SLO, and points to proposals', () => {
    expect(serviceVerdict(service({ status: 'no_slo' }), [], 2, 'Last 1 hour', NOW)).toBe(
      'No SLO yet, so nothing here can be at risk. Over the last 1 hour it served 38.2/s with 0.13% errors and a p99 of 520 ms. The SLO agent has 2 proposals for it waiting in Decisions.',
    )
  })

  it('says how many requests when too few to be a rate', () => {
    expect(serviceVerdict(service({ status: 'no_slo', requests_per_second: 1 / 420, requests: 1, error_rate: 1, p99_ms: 50 }), [], 0, 'Last 1 hour', NOW)).toBe(
      'No SLO yet, so nothing here can be at risk. Over the last 1 hour it served 1 request with 100.00% errors and a p99 of 50 ms.',
    )
    expect(serviceVerdict(service({ status: 'no_slo', requests: 38.2 * 3600 }), [], 0, 'Last 1 hour', NOW)).toMatch(/it served 38\.2\/s with/)
  })

  it('does not count an SLO with no requests as on target', () => {
    const slos = [slo({ id: 'a' }), slo({ id: 'b', operation_name: 'GET /never', budget_status: 'no_data', budget_remaining: null })]
    expect(serviceVerdict(service(), slos, 0, 'Last 1 hour', NOW)).toMatch(/^1 of its 2 SLOs is on target; 1 saw no requests in its window\./)
  })

  it('says an SLO whose operation stopped serving is on an operation that served no requests', () => {
    // Its outgoing calls go on, and the service's traffic here counts them
    const stopped = slo({ id: 's', operation_name: 'POST /refund', budget_status: 'no_data', budget_remaining: null, budget_status_reason: 'stopped_serving' })
    const idle = slo({ id: 'i', operation_name: 'GET /never', budget_status: 'no_data', budget_remaining: null, budget_status_reason: 'no_requests' })
    expect(serviceVerdict(service({ status: 'no_data' }), [stopped], 0, 'Last 1 hour', NOW)).toMatch(
      /^Its SLOs are on operations that served no requests in their windows, so they can't alert\. Over the last 1 hour it served/,
    )
    expect(serviceVerdict(service({ status: 'no_data' }), [idle, stopped], 0, 'Last 1 hour', NOW)).toMatch(
      /^Its SLOs are on operations that served no requests in their windows, so they can't alert\./,
    )
    expect(serviceVerdict(service(), [slo({ id: 'h' }), stopped], 0, 'Last 1 hour', NOW)).toMatch(
      /^1 of its 2 SLOs is on target; 1 is on an operation that served no requests in its window\. Over the last 1 hour/,
    )
    expect(serviceVerdict(service(), [slo({ id: 'h' }), stopped, idle], 0, 'Last 1 hour', NOW)).toMatch(
      /^1 of its 3 SLOs is on target; 2 are on operations that served no requests in their windows\. Over the last 1 hour/,
    )
    // With nothing called, the words stay
    expect(serviceVerdict(service({ status: 'no_data' }), [idle], 0, 'Last 1 hour', NOW)).toMatch(/^Its SLOs saw no requests in their windows, so they can't alert\./)
  })

  it('says an SLO with too few requests to measure saw too few, and the stopped-serving words still win', () => {
    const few = slo({ id: 'f', operation_name: 'GET /exports', budget_status: 'no_data', budget_remaining: null, budget_status_reason: 'too_few_requests' })
    const idle = slo({ id: 'i', operation_name: 'GET /never', budget_status: 'no_data', budget_remaining: null, budget_status_reason: 'no_requests' })
    const stopped = slo({ id: 's', operation_name: 'POST /refund', budget_status: 'no_data', budget_remaining: null, budget_status_reason: 'stopped_serving' })
    expect(serviceVerdict(service({ status: 'no_data' }), [few], 0, 'Last 1 hour', NOW)).toMatch(
      /^Its SLOs saw too few requests in their windows to measure, so they can't alert\. Over the last 1 hour it served/,
    )
    expect(serviceVerdict(service({ status: 'no_data' }), [idle, few], 0, 'Last 1 hour', NOW)).toMatch(
      /^Its SLOs saw too few requests in their windows to measure, so they can't alert\./,
    )
    expect(serviceVerdict(service(), [slo({ id: 'h' }), few], 0, 'Last 1 hour', NOW)).toMatch(
      /^1 of its 2 SLOs is on target; 1 saw too few requests in its window to measure\. Over the last 1 hour/,
    )
    expect(serviceVerdict(service(), [slo({ id: 'h' }), few, idle], 0, 'Last 1 hour', NOW)).toMatch(
      /^1 of its 3 SLOs is on target; 2 saw too few requests in their windows to measure\. Over the last 1 hour/,
    )
    // An operation that stopped serving is said as before
    expect(serviceVerdict(service({ status: 'no_data' }), [few, stopped], 0, 'Last 1 hour', NOW)).toMatch(
      /^Its SLOs are on operations that served no requests in their windows, so they can't alert\./,
    )
    expect(serviceVerdict(service(), [slo({ id: 'h' }), stopped, few], 0, 'Last 1 hour', NOW)).toMatch(
      /^1 of its 3 SLOs is on target; 2 are on operations that served no requests in their windows\. Over the last 1 hour/,
    )
  })

  it('leaves a whole-service latency SLO, which needs an operation, out of the SLOs on operations that served none', () => {
    const stopped = slo({ id: 's', operation_name: 'POST /refund', budget_status: 'no_data', budget_remaining: null, budget_status_reason: 'stopped_serving' })
    const whole = slo({
      id: 'w', slo_type: 'latency', operation_name: null, name: 'checkout latency', budget_status: 'no_data', budget_remaining: null,
      unmeasurable_reason: 'needs_operation', budget_status_reason: 'needs_operation',
    })
    expect(serviceVerdict(service(), [slo({ id: 'h' }), stopped, whole], 0, 'Last 1 hour', NOW)).toMatch(
      /^1 of its 3 SLOs is on target; 1 is on an operation that served no requests in its window; 1 saw no requests in its window\. Over the last 1 hour/,
    )
    // Beside no SLO that stopped serving, today's words for all of them
    expect(serviceVerdict(service(), [slo({ id: 'h' }), whole], 0, 'Last 1 hour', NOW)).toMatch(
      /^1 of its 2 SLOs is on target; 1 saw no requests in its window\. Over the last 1 hour/,
    )
  })

  it('rests on the summary counts while the SLO list is loading or failed', () => {
    const s = service({ status: 'breached', slo_counts: { breached: 1, healthy: 2 } })
    expect(serviceVerdict(s, null, null, 'Last 1 hour', NOW)).toBe(
      'Its 3 SLOs: 1 breached · 2 healthy. Over the last 1 hour it served 38.2/s with 0.13% errors and a p99 of 520 ms.',
    )
    expect(serviceVerdict(service({ status: 'no_slo' }), null, null, 'Last 1 hour', NOW)).toMatch(/^No SLO yet, .* p99 of 520 ms\.$/)
  })

  it('says when an idle service last sent a span', () => {
    const idle = service({ status: 'no_data', requests_per_second: 0, last_seen: new Date(2026, 9, 24, 18, 2).toISOString() })
    expect(serviceVerdict(idle, [slo({ budget_status: 'no_data' })], 0, 'Last 1 hour', NOW)).toBe(
      "No requests in the last 1 hour. Its last span arrived 24 Oct · 18:02. Its SLOs measure nothing while it is idle, so they can't alert.",
    )
  })
})

describe('service verdict while the telemetry store can’t answer', () => {
  // The store can't answer: the summary's figures are unknown (null), never 0 or "—" in a sentence
  const down = (over: Partial<ServiceInfo> = {}) =>
    service({ requests_per_second: null, requests: null, error_rate: null, p50_ms: null, p99_ms: null, health_score: null, ...over })
  const UNKNOWN = "The telemetry store isn't answering, so its traffic over the last 1 hour is unknown."
  const stopped = slo({ id: 's', operation_name: 'POST /refund', budget_status: 'no_data', budget_remaining: null, budget_status_reason: 'stopped_serving' })
  const idle = slo({ id: 'i', operation_name: 'GET /never', budget_status: 'no_data', budget_remaining: null, budget_status_reason: 'no_requests' })

  it('with no SLO: says its traffic is unknown, then the proposals waiting', () => {
    expect(serviceVerdict(down({ status: 'no_slo' }), [], 1, 'Last 1 hour', NOW)).toBe(
      "No SLO yet, so nothing here can be at risk. The telemetry store isn't answering, so its traffic over the last 1 hour is unknown. The SLO agent has 1 proposal for it waiting in Decisions.",
    )
    expect(serviceVerdict(down({ status: 'no_slo' }), [], 0, 'Last 1 hour', NOW)).toBe(`No SLO yet, so nothing here can be at risk. ${UNKNOWN}`)
  })

  it('never says it had no requests', () => {
    for (const verdict of [
      serviceVerdict(down({ status: 'no_slo' }), [], 0, 'Last 1 hour', NOW),
      serviceVerdict(down({ status: 'no_data' }), [idle], 0, 'Last 1 hour', NOW),
    ]) {
      expect(verdict).not.toMatch(/No requests in|—/)
    }
  })

  it('on the summary counts while the SLO list loads', () => {
    expect(serviceVerdict(down({ status: 'breached', slo_counts: { breached: 1, healthy: 2 } }), null, null, 'Last 1 hour', NOW)).toBe(
      `Its 3 SLOs: 1 breached · 2 healthy. ${UNKNOWN}`,
    )
  })

  it('with an SLO out of date', () => {
    expect(serviceVerdict(down({ status: 'stale' }), [slo({ budget_status: 'stale' })], 0, 'Last 1 hour', NOW)).toBe(
      `POST /payments availability couldn't be measured lately, so its figures are older ones and may not hold now. ${UNKNOWN}`,
    )
  })

  it('with its SLOs warming up', () => {
    expect(serviceVerdict(down({ status: 'warming_up' }), [slo({ budget_status: 'warming_up' })], 0, 'Last 1 hour', NOW)).toBe(
      `checkout's SLOs are warming up: they are measured, but raise no budget warnings until they have 24 hours of history. ${UNKNOWN}`,
    )
  })

  it('with all its SLOs on target', () => {
    expect(serviceVerdict(down(), [slo({ id: 'a' }), slo({ id: 'b', operation_name: 'POST /checkout' })], 0, 'Last 1 hour', NOW)).toBe(
      `All 2 of its SLOs are on target. ${UNKNOWN}`,
    )
  })

  it('with some of its SLOs on target', () => {
    expect(serviceVerdict(down(), [slo({ id: 'a' }), idle], 0, 'Last 1 hour', NOW)).toBe(
      `1 of its 2 SLOs is on target; 1 saw no requests in its window. ${UNKNOWN}`,
    )
  })

  it('with an SLO that needs an operation', () => {
    const whole = slo({ slo_type: 'latency', operation_name: null, name: 'checkout latency', budget_status: 'no_data', unmeasurable_reason: 'needs_operation' })
    expect(serviceVerdict(down({ status: 'no_data' }), [whole], 0, 'Last 1 hour', NOW)).toBe(
      `checkout latency needs an operation, so it isn't measured. ${UNKNOWN}`,
    )
  })

  it('with SLOs that measured nothing, on operations that stopped serving or not', () => {
    expect(serviceVerdict(down({ status: 'no_data' }), [stopped], 0, 'Last 1 hour', NOW)).toBe(
      `Its SLOs are on operations that served no requests in their windows, so they can't alert. ${UNKNOWN}`,
    )
    expect(serviceVerdict(down({ status: 'no_data' }), [idle], 0, 'Last 1 hour', NOW)).toBe(
      `Its SLOs saw no requests in their windows, so they can't alert. ${UNKNOWN}`,
    )
  })

  it('in the cases with no traffic sentence, says what it said', () => {
    expect(serviceVerdict(down({ status: 'breached' }), [slo({ budget_status: 'breached' })], 0, 'Last 1 hour', NOW)).toBe(
      serviceVerdict(service({ status: 'breached' }), [slo({ budget_status: 'breached' })], 0, 'Last 1 hour', NOW),
    )
    expect(serviceVerdict(down(), [slo({ budget_remaining: 0.62 })], 0, 'Last 1 hour', NOW)).toBe(
      serviceVerdict(service(), [slo({ budget_remaining: 0.62 })], 0, 'Last 1 hour', NOW),
    )
  })

  it('over the range picked', () => {
    expect(serviceVerdict(down({ status: 'no_slo' }), [], 0, 'Last 6 hours', NOW)).toBe(
      "No SLO yet, so nothing here can be at risk. The telemetry store isn't answering, so its traffic over the last 6 hours is unknown.",
    )
  })
})

describe('health breakdown', () => {
  it('lists the scorer parts in a fixed order, with their weights', () => {
    expect(
      healthBreakdown({
        slo_compliance: { score: 57, weight: 0.2 },
        error_rate: { score: 88, weight: 0.3 },
        latency: { score: 79, weight: 0.25 },
      }).map(p => p.label),
    ).toEqual(['Error rate', 'Latency', 'SLOs'])
    expect(healthBreakdown(undefined)).toEqual([])
  })
})
