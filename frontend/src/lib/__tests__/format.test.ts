import { describe, it, expect } from 'vitest'
import { localInputToIso } from '../format'

describe('localInputToIso', () => {
  it('turns a datetime-local value (local time) into a UTC timestamp', () => {
    const iso = localInputToIso('2026-10-20T14:30')
    expect(iso).toMatch(/Z$/)
    expect(new Date(iso!).getTime()).toBe(new Date(2026, 9, 20, 14, 30).getTime())
  })

  it('returns null for an empty or invalid value', () => {
    expect(localInputToIso('')).toBeNull()
    expect(localInputToIso('not a date')).toBeNull()
  })
})

describe('formatSloTarget', () => {
  it('reads availability as a percentage and latency as milliseconds', async () => {
    const { formatSloTarget } = await import('../format')
    expect(formatSloTarget('availability', 0.999)).toBe('99.90%')
    expect(formatSloTarget('latency', 300)).toBe('300 ms')
    expect(formatSloTarget('latency', 12.5)).toBe('12.5 ms')
  })
})
