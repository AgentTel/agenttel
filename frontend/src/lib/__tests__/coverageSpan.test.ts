import { describe, it, expect } from 'vitest'
import { coverageSpan, coverageSpanShort, formatCoverage, measuredOver } from '../format'
import table from './coverage-span-cases.json'

// One table for both sides: the backend's coverage_span and measured_over (platform/slo/windows.py) read it too
// (backend/tests/test_budget_left_says_its_span.py), so the agents' messages and the pages say a span the same way.
const NOW = new Date(table.now)

describe('coverageSpan, coverageSpanShort and measuredOver, from the shared table', () => {
  it.each(table.cases)('$name', ({ covered_from, window_days, span, label, short }) => {
    expect(coverageSpan(covered_from, window_days, NOW)).toBe(span)
    expect(measuredOver(covered_from, window_days, NOW)).toBe(label)
    expect(coverageSpanShort(covered_from, window_days, NOW)).toBe(short)
  })

  it('says the span as the SLO page\'s coverage line does', () => {
    for (const { covered_from, window_days, span } of table.cases) {
      const line = formatCoverage(covered_from, window_days, NOW)
      expect(line?.text ?? null).toBe(span === null ? null : `Measured over the last ${span}`)
    }
  })

  it('has a day and a bit, under a day in hours, the whole window, and each unit, long and short', () => {
    const spans = table.cases.map(c => c.span)
    expect(spans).toEqual(expect.arrayContaining(['1.1 of 30 days', '18 hours of 30 days', null]))
    expect(spans.some(s => s?.includes('minute'))).toBe(true)
    expect(spans.some(s => s?.endsWith('of 1 day'))).toBe(true)
    const shorts = table.cases.map(c => c.short)
    expect(shorts).toEqual(expect.arrayContaining(['1.1 of 30 d', '18 h of 30 d', '15 min of 7 d', '18 h of 1 d', null]))
  })

  it('says nothing of a start it can\'t read', () => {
    expect(coverageSpan('not a time', 30, NOW)).toBeNull()
    expect(measuredOver(undefined, 30, NOW)).toBe('')
    expect(coverageSpanShort('not a time', 30, NOW)).toBeNull()
  })
})
