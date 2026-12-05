import { describe, it, expect } from 'vitest'
import type { TimeseriesMeta } from '@/api/client'
import { chartStep } from '../useMetrics'

// The step a chart draws at is the one the store answered its reads at (issue 441): past the minute horizon the hourly
// rollup's, whatever was asked. The asked one only while nothing has answered, or where the answer doesn't say
const MIN = 60_000
const ASKED = 15 * MIN
const answered = (stepSeconds: number) => ({
  meta: { as_of: '2026-11-30T12:00:00Z', from: '2026-11-20T00:00:00Z', to: '2026-11-21T00:00:00Z', step_seconds: stepSeconds, resolution_seconds: 3600, settle_seconds: 300, source: 'spans' } as TimeseriesMeta,
})

describe('chartStep', () => {
  it('the step the store answered at, not the one asked for: a 15-minute ask answered hourly draws hourly', () => {
    expect(chartStep(ASKED, answered(3600))).toBe(60 * MIN)
    expect(chartStep(ASKED, answered(900))).toBe(ASKED)
  })

  it('the asked step while the reads load: nothing has answered yet', () => {
    expect(chartStep(ASKED)).toBe(ASKED)
    expect(chartStep(ASKED, undefined)).toBe(ASKED)
    expect(chartStep(ASKED, undefined, undefined)).toBe(ASKED)
  })

  it('a read that answered and one still loading: the one that answered', () => {
    expect(chartStep(ASKED, undefined, answered(3600))).toBe(60 * MIN)
    expect(chartStep(ASKED, answered(3600), undefined)).toBe(60 * MIN)
  })

  it('a read without step_seconds (no meta, or a server whose meta has none): the asked step', () => {
    expect(chartStep(ASKED, { meta: null })).toBe(ASKED)
    // The envelope's own meta, and none of the read's
    expect(chartStep(ASKED, { meta: { timestamp: '2026-11-30T12:00:00Z', request_id: 'r' } as unknown as TimeseriesMeta })).toBe(ASKED)
    for (const bad of [0, -60, Number.NaN, Number.POSITIVE_INFINITY]) expect(chartStep(ASKED, answered(bad))).toBe(ASKED)
    // Beside a read that says: that one's
    expect(chartStep(ASKED, { meta: null }, answered(3600))).toBe(60 * MIN)
  })

  it('reads answered at different steps: the coarsest, so neither read’s own spacing is drawn as a gap', () => {
    expect(chartStep(ASKED, answered(3600), answered(900))).toBe(60 * MIN)
    expect(chartStep(ASKED, answered(900), answered(3600))).toBe(60 * MIN)
  })
})
