import { describe, it, expect } from 'vitest'
import { coverageSpan, formatCoverage, measuredOver } from '../format'
import table from './coverage-span-cases.json'

// One table for both sides: the backend's coverage_span and measured_over (platform/slo/windows.py) read it too
// (backend/tests/test_budget_left_says_its_span.py), so the agents' messages and the pages say a span the same way.
const NOW = new Date(table.now)

describe('coverageSpan and measuredOver, from the shared table', () => {
  it.each(table.cases)('$name', ({ covered_from, window_days, span, label }) => {
    expect(coverageSpan(covered_from, window_days, NOW)).toBe(span)
    expect(measuredOver(covered_from, window_days, NOW)).toBe(label)
  })

  it('says the span as the SLO page\'s coverage line does', () => {
    for (const { covered_from, window_days, span } of table.cases) {
      const line = formatCoverage(covered_from, window_days, NOW)
      expect(line?.text ?? null).toBe(span === null ? null : `Measured over the last ${span}`)
    }
  })

  it('has UX\'s own spans, the whole window, and each unit', () => {
    const spans = table.cases.map(c => c.span)
    expect(spans).toEqual(expect.arrayContaining(['1.1 of 30 days', '18 hours of 30 days', null]))
    expect(spans.some(s => s?.includes('minute'))).toBe(true)
    expect(spans.some(s => s?.endsWith('of 1 day'))).toBe(true)
  })

  it('says nothing of a start it can\'t read', () => {
    expect(coverageSpan('not a time', 30, NOW)).toBeNull()
    expect(measuredOver(undefined, 30, NOW)).toBe('')
  })
})
