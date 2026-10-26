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
    expect(formatSloTarget('latency', 0.33)).toBe('0.33 ms')
  })

  it('never renders a latency target as a percentage', async () => {
    const { formatSloTarget } = await import('../format')
    for (const ms of [0.33, 49, 242, 4600]) {
      expect(formatSloTarget('latency', ms)).not.toContain('%')
    }
  })
})

describe('formatMs', () => {
  it('rounds by the same steps as the agent: whole ms from 10, 0.1 from 1, 0.01 below', async () => {
    const { formatMs } = await import('../format')
    expect(formatMs(658.6329136143916)).toBe('659 ms')
    expect(formatMs(2.345)).toBe('2.3 ms')
    expect(formatMs(0.29817034202517106)).toBe('0.3 ms')
    expect(formatMs(0.004)).toBe('<0.01 ms')
    expect(formatMs(0)).toBe('0 ms')
  })

  it('switches to seconds from a second, and shows a dash for no value', async () => {
    const { formatMs } = await import('../format')
    expect(formatMs(1700)).toBe('1.7 s')
    expect(formatMs(999.7)).toBe('1 s')
    expect(formatMs(12_400)).toBe('12 s')
    expect(formatMs(null)).toBe('—')
    expect(formatMs(undefined)).toBe('—')
    expect(formatMs(Number.NaN)).toBe('—')
  })
})

describe('formatSloValue', () => {
  it('reads a baseline in its SLO unit', async () => {
    const { formatSloValue } = await import('../format')
    expect(formatSloValue('availability', 0.99934)).toBe('99.93%')
    expect(formatSloValue('latency', 0.29817034202517106)).toBe('0.3 ms')
  })
})

describe('formatHours', () => {
  it('reads minutes, hours, then days and hours', async () => {
    const { formatHours } = await import('../format')
    expect(formatHours(0.75)).toBe('45 min')
    expect(formatHours(18.2)).toBe('18 h')
    expect(formatHours(180)).toBe('7 d 12 h')
    expect(formatHours(48)).toBe('2 d')
  })
})
