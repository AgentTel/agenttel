import { describe, it, expect } from 'vitest'
import type { SloRules } from '@/api/client'
import {
  availabilityHint,
  heldPhrase,
  objectiveHint,
  parseAvailabilityTarget,
  parseObjective,
  parseThreshold,
  previewSpan,
  previewStatement,
  previewStatementShort,
  roundHalfEven,
  shareSpan,
  thresholdHint,
} from '../sloForm'

const rules: SloRules = {
  window_days: [7, 28, 30, 90],
  availability_target: { min: 0.9, max: 0.99999 },
  latency_threshold_min_ms: 0.001,
  latency_objective: { min: 0.9, max: 0.999, default: 0.99 },
}

describe('previewStatement', () => {
  it.each([
    [300, '300 ms'],
    [1000, '1000 ms'],
    [1.27, '1.27 ms'],
    [0.33, '0.33 ms'],
    [0.003, '0.003 ms'],
    [12.5, '12.5 ms'],
    [1.2345, '1.234 ms'],
  ])('prints a threshold of %s as %s, as the API does', (ms, text) => {
    expect(previewStatement('latency', ms, 0.99)).toBe(`99% of requests under ${text}`)
    expect(previewStatementShort('latency', ms, 0.99)).toBe(`99% under ${text}`)
  })

  it('prints an objective with the digits it has', () => {
    expect(previewStatement('latency', 300, 0.999)).toBe('99.9% of requests under 300 ms')
    expect(previewStatement('latency', 300, 0.9)).toBe('90% of requests under 300 ms')
    expect(previewStatement('availability', 0.99999, 0)).toBe('99.999% availability')
    expect(previewStatementShort('availability', 0.999, 0)).toBe('99.9%')
  })
})

describe('parseAvailabilityTarget', () => {
  it('takes a percentage and sends the fraction', () => {
    expect(parseAvailabilityTarget('99.9', rules)).toEqual({ value: 0.999, error: '' })
    expect(parseAvailabilityTarget('97.89 %', rules)).toEqual({ value: 0.9789, error: '' })
    expect(parseAvailabilityTarget('99,95', rules)).toEqual({ value: 0.9995, error: '' })
  })

  it('explains what is wrong, with the range from the rules', () => {
    expect(parseAvailabilityTarget('0.999', rules).error).toBe('That looks like a fraction. Enter a percentage: for 0.999, type 99.9.')
    expect(parseAvailabilityTarget('85', rules).error).toBe('Enter a value between 90% and 99.999%.')
    expect(parseAvailabilityTarget('99.99999', rules).error).toBe('Enter a value between 90% and 99.999%.')
    expect(parseAvailabilityTarget('99.9995', rules).error).toBe('Enter a value between 90% and 99.999%.')
    expect(parseAvailabilityTarget('99.9x', rules).error).toBe('Enter a number, like 99.9.')
    expect(parseAvailabilityTarget('', rules).error).toBe('Enter a target, like 99.9.')
    expect(parseAvailabilityTarget('90', rules).value).toBe(0.9)
    expect(parseAvailabilityTarget('99.999', rules).value).toBe(0.99999)
  })

  it('names no range until the rules load, and the API still refuses one out of range', () => {
    expect(parseAvailabilityTarget('85', undefined)).toEqual({ value: 0.85, error: '' })
    expect(availabilityHint(undefined)).toBeUndefined()
  })
})

describe('parseObjective', () => {
  it('stops at the rules, not at what availability allows', () => {
    expect(parseObjective('99', rules)).toEqual({ value: 0.99, error: '' })
    expect(parseObjective('99.9', rules)).toEqual({ value: 0.999, error: '' })
    expect(parseObjective('99.95', rules).error).toBe('Enter a value between 90% and 99.9%.')
    expect(parseObjective('89', rules).error).toBe('Enter a value between 90% and 99.9%.')
    expect(parseObjective('0.99', rules).error).toBe('That looks like a fraction. Enter a percentage: for 0.99, type 99.')
    expect(parseObjective('', rules).error).toBe('Enter an objective, like 99.')
    expect(parseObjective('abc', rules).error).toBe('Enter a number, like 99.')
  })
})

describe('parseThreshold', () => {
  it('takes milliseconds down to the rules, fractions included', () => {
    expect(parseThreshold('750', rules)).toEqual({ value: 750, error: '' })
    expect(parseThreshold('750 ms', rules)).toEqual({ value: 750, error: '' })
    expect(parseThreshold('12.5', rules)).toEqual({ value: 12.5, error: '' })
    expect(parseThreshold('0.001', rules)).toEqual({ value: 0.001, error: '' })
    expect(parseThreshold('0.0005', rules).error).toBe('Enter a threshold of at least 0.001 ms.')
    expect(parseThreshold('0', rules).error).toBe('Enter a threshold of at least 0.001 ms.')
    expect(parseThreshold('fast', rules).error).toBe('Enter a number of milliseconds, like 300.')
    expect(parseThreshold('', rules).error).toBe('Enter a threshold in milliseconds.')
  })
})

describe('hints', () => {
  it('are built from the rules', () => {
    expect(availabilityHint(rules)).toBe('Between 90% and 99.999%.')
    expect(thresholdHint(rules)).toBe('A request slower than this counts against the budget. In milliseconds, from 0.001. Requests within about 2% of it can count as under.')
    expect(objectiveHint(rules)).toBe('The share of requests that should be under the threshold. Between 90% and 99.9%.')
    expect(thresholdHint({ ...rules, latency_threshold_min_ms: 0.5 })).toContain('from 0.5.')
    expect(objectiveHint({ ...rules, latency_objective: { min: 0.95, max: 0.99, default: 0.99 } })).toContain('Between 95% and 99%.')
  })
})

describe('previewSpan', () => {
  const NOW = new Date('2026-11-01T12:00:00Z')
  const inHours = (h: number) => new Date(NOW.getTime() + h * 3_600_000).toISOString()

  it("names a young operation's own hours, not the store's history", () => {
    const store = new Date(NOW.getTime() - 11 * 86_400_000).toISOString()
    expect(previewSpan({ covered_from: store, warming_up_until: inHours(15) }, 30, NOW)).toBe('the last 9 h')
    expect(previewSpan({ covered_from: store, warming_up_until: inHours(23.75) }, 30, NOW)).toBe('less than 1 h')
    expect(previewSpan({ covered_from: store, warming_up_until: null }, 30, NOW)).toBe('the last 11 days')
    expect(previewSpan({ covered_from: null }, 30, NOW)).toBe('the last 30 days')
  })
})

describe('shareSpan', () => {
  const READ = '2026-11-03T12:00:00Z'
  const before = (h: number) => new Date(Date.parse(READ) - h * 3_600_000).toISOString()

  // Each answer is span_words's (platform/slo/proposals.py), run on the same spans
  it.each([
    [336, 'the last 14 days'],
    [9.4 * 24, 'the last 9 days'],
    // Half to even, as Python rounds: 9.5 days is 10, and so is 10.5
    [9.5 * 24, 'the last 10 days'],
    [10.5 * 24, 'the last 10 days'],
    [48, 'the last 2 days'],
    [47.9, 'the last 48 hours'],
    [47.4, 'the last 47 hours'],
    [30, 'the last 30 hours'],
    [24.5, 'the last 24 hours'],
    [25.5, 'the last 26 hours'],
    [24, 'the last 24 hours'],
    // Under a day only the hours it has
    [23.9, 'the last 23 hours'],
    [2, 'the last 2 hours'],
    [1.99, 'the last 1 hour'],
    [1, 'the last 1 hour'],
    // Under an hour, as the SLO page says it: never "the last 1 hour" about minutes
    [0.99, 'less than 1 hour'],
    [0.5, 'less than 1 hour'],
    [0.05, 'less than 1 hour'],
    [0, 'less than 1 hour'],
  ])('reads %f hours as %s', (hours, words) => {
    expect(shareSpan(before(hours), READ, 14)).toBe(words)
  })

  it('counts to when the share was read, not to now', () => {
    expect(shareSpan(before(9 * 24), READ, 14)).toBe('the last 9 days')
  })

  it('names the days asked for without a start', () => {
    expect(shareSpan(null, READ, 14)).toBe('the last 14 days')
    expect(shareSpan('not a time', READ, 14)).toBe('the last 14 days')
  })
})

describe('roundHalfEven', () => {
  it('rounds a half to the even side, as Python does', () => {
    expect([0.5, 1.5, 2.5, 9.5, 10.5, 10.4, 10.6].map(roundHalfEven)).toEqual([0, 2, 2, 10, 10, 10, 11])
  })
})

describe('heldPhrase', () => {
  const NOW = new Date('2026-11-01T12:00:00Z')
  const ago = (h: number) => new Date(NOW.getTime() - h * 3_600_000).toISOString()

  it('names the whole window when all of it is held', () => {
    expect(heldPhrase(null, 30, NOW)).toBe('the last 30 days')
    expect(heldPhrase(ago(24 * 45), 30, NOW)).toBe('the last 30 days')
  })

  it('names what is held when history is short', () => {
    expect(heldPhrase(ago(9.4), 30, NOW)).toBe('the last 9 h')
    expect(heldPhrase(ago(24 * 5.5), 14, NOW)).toBe('the last 5.5 days')
    expect(heldPhrase(ago(24 * 10.8), 30, NOW)).toBe('the last 11 days')
    expect(heldPhrase(ago(0.5), 30, NOW)).toBe('the last 30 min')
  })
})
