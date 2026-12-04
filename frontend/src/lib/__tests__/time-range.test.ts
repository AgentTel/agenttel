import { afterAll, beforeAll, describe, it, expect } from 'vitest'
import {
  DAY,
  HOUR,
  MINUTE,
  TYPING_HINT,
  absoluteLabel,
  absoluteParams,
  effectiveRange,
  lastWeekUtc,
  pagePreset,
  pagePresetFor,
  paramsError,
  parseTimeParam,
  parseTypedRange,
  presetFor,
  rangeError,
  rangeLabel,
  relativeFrom,
  resolveRange,
  shortRangeLabel,
  toParam,
} from '../time-range'

// Local time, as people type and read it: Thursday Oct 29 2026, 14:23:10
const NOW = new Date(2026, 9, 29, 14, 23, 10)
const ago = (ms: number) => new Date(NOW.getTime() - ms)
const local = (y: number, m: number, d: number, h = 0, min = 0) => new Date(y, m, d, h, min)
const days = (from: Date, to: Date) => ({ from: toParam(from), to: toParam(to) })

describe('parseTimeParam', () => {
  it('reads now and now-<n>m|h|d against now', () => {
    expect(parseTimeParam('now', NOW)).toEqual(NOW)
    expect(parseTimeParam('now-15m', NOW)).toEqual(ago(15 * MINUTE))
    expect(parseTimeParam('now-3h', NOW)).toEqual(ago(3 * HOUR))
    expect(parseTimeParam('now-2d', NOW)).toEqual(ago(2 * DAY))
  })

  it('reads ISO 8601, naive meaning UTC as on the server', () => {
    expect(parseTimeParam('2026-10-20T00:00:00Z', NOW)).toEqual(new Date(Date.UTC(2026, 9, 20)))
    expect(parseTimeParam('2026-10-20T10:00:00', NOW)).toEqual(new Date(Date.UTC(2026, 9, 20, 10)))
    expect(parseTimeParam('2026-10-20 10:00', NOW)).toEqual(new Date(Date.UTC(2026, 9, 20, 10)))
    expect(parseTimeParam('2026-10-20T10:00:00+02:00', NOW)).toEqual(new Date(Date.UTC(2026, 9, 20, 8)))
    expect(parseTimeParam('2026-10-20T10:00:00+0200', NOW)).toEqual(new Date(Date.UTC(2026, 9, 20, 8)))
    expect(parseTimeParam('2026-10-20T10:00:00.250Z', NOW)).toEqual(new Date(Date.UTC(2026, 9, 20, 10, 0, 0, 250)))
    expect(parseTimeParam('2026-10-20', NOW)).toEqual(new Date(Date.UTC(2026, 9, 20)))
  })

  it('refuses what the API would', () => {
    for (const bad of ['', 'banana', 'now-3w', 'now+1h', 'now-h', '2026-10-20Z', 'Oct 20', '1h']) {
      expect(parseTimeParam(bad, NOW), bad).toBeNull()
    }
  })

  it('writes instants in UTC with Z, to the second, that read back', () => {
    const d = new Date(Date.UTC(2026, 9, 20, 14, 5, 9, 870))
    expect(toParam(d)).toBe('2026-10-20T14:05:09Z')
    expect(parseTimeParam(toParam(d), NOW)).toEqual(new Date(Date.UTC(2026, 9, 20, 14, 5, 9)))
  })
})

describe('in a time zone ahead of UTC (India, +05:30)', () => {
  const zone = process.env.TZ
  beforeAll(() => {
    process.env.TZ = 'Asia/Kolkata'
  })
  afterAll(() => {
    if (zone === undefined) delete process.env.TZ
    else process.env.TZ = zone
  })

  it('writes params in UTC with Z, not this browser’s offset', () => {
    // The zone is in force: local midnight is 18:30 UTC the day before
    expect(new Date(2026, 9, 20).getTimezoneOffset()).toBe(-330)
    expect(toParam(new Date(2026, 9, 20, 14, 5, 9))).toBe('2026-10-20T08:35:09Z')
    // Typed days are whole local days, written in UTC, and read back as those days
    const typed = parseTypedRange('Oct 20 - Oct 22', NOW)!
    expect(typed).toEqual({ from: '2026-10-19T18:30:00Z', to: '2026-10-22T18:30:00Z' })
    expect(rangeLabel(typed.from, typed.to, NOW)).toBe('Oct 20 – Oct 22')
    // As Copy link pins a range ending now
    expect(absoluteParams('now-7d', 'now', new Date(2026, 9, 29, 14, 23, 10))).toEqual({
      from: '2026-10-22T08:53:10Z',
      to: '2026-10-29T08:53:10Z',
    })
  })

  it('still reads an old link’s offsets, as the same instants and range', () => {
    const old = { from: '2026-10-20T00:00:00+05:30', to: '2026-10-23T00:00:00+05:30' }
    const now = { from: '2026-10-19T18:30:00Z', to: '2026-10-22T18:30:00Z' }
    expect(parseTimeParam(old.from, NOW)).toEqual(parseTimeParam(now.from, NOW))
    expect(parseTimeParam(old.to, NOW)).toEqual(parseTimeParam(now.to, NOW))
    expect(resolveRange(old.from, old.to, NOW)).toEqual(resolveRange(now.from, now.to, NOW))
    expect(rangeLabel(old.from, old.to, NOW)).toBe('Oct 20 – Oct 22')
    expect(effectiveRange(old.from, old.to, 'now-1h', NOW)).toEqual({ ...old, fromUrl: true })
    // A link written in UTC with +00:00, and one without the colon
    expect(parseTimeParam('2026-10-19T18:30:00+00:00', NOW)).toEqual(parseTimeParam(now.from, NOW))
    expect(parseTimeParam('2026-10-20T00:00:00+0530', NOW)).toEqual(parseTimeParam(now.from, NOW))
  })
})

describe('validation', () => {
  it('takes a range the API takes', () => {
    expect(paramsError('now-1h', 'now', NOW)).toBeNull()
    expect(paramsError('now-90d', 'now', NOW)).toBeNull()
    // A client clock up to a minute ahead is allowed
    expect(rangeError(ago(HOUR), new Date(NOW.getTime() + 30_000), NOW)).toBeNull()
  })

  it('says why it refuses one, in plain English', () => {
    expect(paramsError('now', 'now-1h', NOW)).toBe('The start has to be before the end.')
    expect(paramsError('now-1h', 'now-1h', NOW)).toBe('The start has to be before the end.')
    expect(paramsError('now-91d', 'now', NOW)).toBe('A range covers at most 90 days.')
    expect(rangeError(ago(HOUR), new Date(NOW.getTime() + 2 * MINUTE), NOW)).toBe('That range ends in the future.')
    expect(rangeError(new Date(NOW.getTime() + DAY), new Date(NOW.getTime() + 2 * DAY), NOW)).toBe(
      'That range starts in the future.',
    )
    expect(paramsError('banana', 'now', NOW)).toBe(TYPING_HINT)
  })

  it('resolves a pair, or nothing when either side is unreadable', () => {
    expect(resolveRange('now-1h', 'now', NOW)).toEqual({ start: ago(HOUR), end: NOW })
    expect(resolveRange('now-1h', 'later', NOW)).toBeNull()
  })
})

describe('effectiveRange', () => {
  it('is the page default, ending now, when the URL names none', () => {
    expect(effectiveRange(null, null, 'now-1h', NOW)).toEqual({ from: 'now-1h', to: 'now', fromUrl: false })
    expect(effectiveRange(null, null, 'now-30d', NOW)).toEqual({ from: 'now-30d', to: 'now', fromUrl: false })
  })

  it("is the URL's when it's valid; a from alone ends now", () => {
    expect(effectiveRange('now-6h', 'now', 'now-1h', NOW)).toEqual({ from: 'now-6h', to: 'now', fromUrl: true })
    expect(effectiveRange('now-6h', null, 'now-1h', NOW)).toEqual({ from: 'now-6h', to: 'now', fromUrl: true })
    expect(effectiveRange(' now-6h ', '', 'now-1h', NOW)).toEqual({ from: 'now-6h', to: 'now', fromUrl: true })
  })

  it('falls back to the default for a range the API would refuse', () => {
    for (const [from, to] of [['banana', 'now'], ['now-120d', 'now'], ['now-1h', '2099-01-01T00:00:00Z'], [null, 'now']]) {
      expect(effectiveRange(from, to, 'now-7d', NOW).from, `${from} ${to}`).toBe('now-7d')
    }
    expect(effectiveRange(null, null, 'nonsense', NOW).from).toBe('now-1h')
  })
})

describe('parseTypedRange', () => {
  it('reads a length back from now as a live range', () => {
    expect(parseTypedRange('15m', NOW)).toEqual({ from: 'now-15m', to: 'now' })
    expect(parseTypedRange('3h', NOW)).toEqual({ from: 'now-3h', to: 'now' })
    expect(parseTypedRange('2d', NOW)).toEqual({ from: 'now-2d', to: 'now' })
    expect(parseTypedRange('90d', NOW)).toEqual({ from: 'now-90d', to: 'now' })
    expect(parseTypedRange(' 3 H ', NOW)).toEqual({ from: 'now-3h', to: 'now' })
    expect(parseTypedRange('last 3 hours', NOW)).toEqual({ from: 'now-3h', to: 'now' })
    expect(parseTypedRange('Last 15 minutes', NOW)).toEqual({ from: 'now-15m', to: 'now' })
    expect(parseTypedRange('last hour', NOW)).toEqual({ from: 'now-1h', to: 'now' })
    expect(parseTypedRange('2w', NOW)).toEqual({ from: 'now-14d', to: 'now' })
    expect(parseTypedRange('now-6h', NOW)).toEqual({ from: 'now-6h', to: 'now' })
  })

  it('reads dates as whole local days', () => {
    const oct20to22 = days(local(2026, 9, 20), local(2026, 9, 23))
    expect(parseTypedRange('Oct 20 - Oct 22', NOW)).toEqual(oct20to22)
    expect(parseTypedRange('Oct 20–22', NOW)).toEqual(oct20to22)
    expect(parseTypedRange('oct 20 to oct 22', NOW)).toEqual(oct20to22)
    expect(parseTypedRange('October 20 — 22', NOW)).toEqual(oct20to22)
    expect(parseTypedRange('Oct 20', NOW)).toEqual(days(local(2026, 9, 20), local(2026, 9, 21)))
  })

  it('takes the latest such date not in the future when there is no year', () => {
    expect(parseTypedRange('Nov 5', NOW)).toEqual(days(local(2025, 10, 5), local(2025, 10, 6)))
    expect(parseTypedRange('Dec 30 - Jan 2', NOW)).toEqual(days(local(2025, 11, 30), local(2026, 0, 3)))
  })

  it('reads a year on either side', () => {
    const lastYear = days(local(2025, 9, 20), local(2025, 9, 23))
    expect(parseTypedRange('Oct 20, 2025 - Oct 22, 2025', NOW)).toEqual(lastYear)
    expect(parseTypedRange('Oct 20 - 22, 2025', NOW)).toEqual(lastYear)
    expect(parseTypedRange('Oct 20 2025 - Oct 22', NOW)).toEqual(lastYear)
  })

  it('ends a range that runs past now at now', () => {
    expect(parseTypedRange('Oct 29', NOW)).toEqual({ from: toParam(local(2026, 9, 29)), to: toParam(NOW) })
  })

  it('reads its own labels back, times included', () => {
    expect(parseTypedRange('Oct 20, 14:00 – 16:30', NOW)).toEqual(days(local(2026, 9, 20, 14), local(2026, 9, 20, 16, 30)))
    expect(parseTypedRange('Oct 20, 14:00 – Oct 21, 09:00', NOW)).toEqual(
      days(local(2026, 9, 20, 14), local(2026, 9, 21, 9)),
    )
    for (const label of ['Oct 20 – Oct 22', 'Oct 20, 14:00 – 16:30', 'Dec 30, 2025 – Jan 2, 2026']) {
      const typed = parseTypedRange(label, NOW)!
      expect(rangeLabel(typed.from, typed.to, NOW), label).toBe(label)
    }
  })

  it('reads nothing else', () => {
    for (const bad of ['', 'banana', 'hour', '0m', '3x', 'Feb 30', 'Foo 20', 'Oct', 'Oct 20, 14:00', 'Oct 20 - Oct 22 - Oct 24', 'Oct 20, 25:00 - 26:00', '2026-10-20']) {
      expect(parseTypedRange(bad, NOW), bad).toBeNull()
    }
  })

  it('leaves the rules to paramsError', () => {
    const tooLong = parseTypedRange('120d', NOW)!
    expect(paramsError(tooLong.from, tooLong.to, NOW)).toBe('A range covers at most 90 days.')
    const future = parseTypedRange('Oct 20, 2027', NOW)!
    expect(paramsError(future.from, future.to, NOW)).toBe('That range starts in the future.')
  })
})

describe('labels', () => {
  it('names the presets, matching them by length', () => {
    expect(rangeLabel('now-15m', 'now', NOW)).toBe('Last 15 minutes')
    expect(rangeLabel('now-1h', 'now', NOW)).toBe('Last 1 hour')
    expect(rangeLabel('now-60m', 'now', NOW)).toBe('Last 1 hour')
    expect(rangeLabel('now-24h', 'now', NOW)).toBe('Last 24 hours')
    expect(rangeLabel('now-1d', 'now', NOW)).toBe('Last 24 hours')
    expect(rangeLabel('now-7d', 'now', NOW)).toBe('Last 7 days')
    expect(rangeLabel('now-90d', 'now', NOW)).toBe('Last 90 days')
  })

  it('names other lengths in their largest whole unit', () => {
    expect(rangeLabel('now-3h', 'now', NOW)).toBe('Last 3 hours')
    expect(rangeLabel('now-45m', 'now', NOW)).toBe('Last 45 minutes')
    expect(rangeLabel('now-1m', 'now', NOW)).toBe('Last 1 minute')
    expect(rangeLabel('now-48h', 'now', NOW)).toBe('Last 2 days')
    expect(rangeLabel('now-2d', 'now-1d', NOW)).toBe('2 days ago – 1 day ago')
  })

  it('names fixed ranges by day, or by time within a day', () => {
    expect(absoluteLabel(local(2026, 9, 20), local(2026, 9, 23), NOW)).toBe('Oct 20 – Oct 22')
    expect(absoluteLabel(local(2026, 9, 20), local(2026, 9, 21), NOW)).toBe('Oct 20')
    expect(absoluteLabel(local(2026, 9, 20, 14), local(2026, 9, 20, 16, 30), NOW)).toBe('Oct 20, 14:00 – 16:30')
    expect(absoluteLabel(local(2026, 9, 20, 14), local(2026, 9, 21, 9), NOW)).toBe('Oct 20, 14:00 – Oct 21, 09:00')
  })

  it('shows a year only when it is not this one', () => {
    expect(absoluteLabel(local(2025, 9, 20), local(2025, 9, 23), NOW)).toBe('Oct 20 – Oct 22, 2025')
    expect(absoluteLabel(local(2025, 11, 30), local(2026, 0, 3), NOW)).toBe('Dec 30, 2025 – Jan 2, 2026')
    expect(absoluteLabel(local(2025, 9, 20, 14), local(2025, 9, 20, 15), NOW)).toBe('Oct 20, 2025, 14:00 – 15:00')
  })

  it('names params the same way, and a range from a fixed start to now', () => {
    expect(rangeLabel(toParam(local(2026, 9, 20)), toParam(local(2026, 9, 23)), NOW)).toBe('Oct 20 – Oct 22')
    expect(rangeLabel(toParam(local(2026, 9, 26)), 'now', NOW)).toBe('Since Oct 26')
    expect(rangeLabel(toParam(local(2026, 9, 26, 9, 30)), 'now', NOW)).toBe('Since Oct 26, 09:30')
  })
})

describe('helpers', () => {
  it('finds the preset a range is', () => {
    expect(presetFor('now-1d', 'now')?.label).toBe('Last 24 hours')
    expect(presetFor('now-3h', 'now')).toBeNull()
    expect(presetFor('now-1h', 'now-5m')).toBeNull()
  })

  it('turns a length into a relative from, in a preset spelling where there is one', () => {
    expect(relativeFrom(HOUR)).toBe('now-1h')
    expect(relativeFrom(DAY)).toBe('now-24h')
    expect(relativeFrom(3 * HOUR)).toBe('now-3h')
    expect(relativeFrom(2 * DAY)).toBe('now-2d')
    expect(relativeFrom(90 * MINUTE)).toBe('now-90m')
    expect(relativeFrom(61_000)).toBe('now-1m')
    expect(relativeFrom(5_000)).toBe('now-1m')
  })

  it('resolves relative params for an endpoint that reads only ISO', () => {
    expect(absoluteParams('now-7d', 'now', NOW)).toEqual({ from: toParam(ago(7 * DAY)), to: toParam(NOW) })
    expect(absoluteParams('2026-10-20T00:00:00Z', 'now', NOW).from).toBe('2026-10-20T00:00:00Z')
  })
})

describe('shortRangeLabel', () => {
  it('says a live range in a few characters, and a fixed one as Range', () => {
    expect(shortRangeLabel('now-6h', 'now')).toBe('6h')
    expect(shortRangeLabel('now-30d', 'now')).toBe('30d')
    expect(shortRangeLabel('now-90m', 'now')).toBe('90m')
    expect(shortRangeLabel('2026-10-20T00:00:00Z', '2026-10-22T00:00:00Z')).toBe('Range')
    expect(shortRangeLabel('now-2d', 'now-1d')).toBe('Range')
  })
})

describe('page presets', () => {
  it('last week is Monday to Monday in UTC, whatever the day this week', () => {
    expect(lastWeekUtc(new Date(Date.UTC(2026, 9, 29, 14, 0)))).toEqual({ from: '2026-10-19', to: '2026-10-26' })
    // Monday just after midnight UTC: the week that just ended
    expect(lastWeekUtc(new Date(Date.UTC(2026, 9, 26, 0, 5)))).toEqual({ from: '2026-10-19', to: '2026-10-26' })
    // Sunday late: still the week before
    expect(lastWeekUtc(new Date(Date.UTC(2026, 10, 1, 23, 59)))).toEqual({ from: '2026-10-19', to: '2026-10-26' })
    // Across a year
    expect(lastWeekUtc(new Date(Date.UTC(2027, 0, 6)))).toEqual({ from: '2026-12-28', to: '2027-01-04' })
  })

  it('finds the preset a range is: relative ones by duration, others exactly', () => {
    const presets = [pagePreset('now-7d'), { label: 'Last week', hint: 'Mon–Sun', range: lastWeekUtc }]
    expect(pagePresetFor(presets, 'now-168h', 'now', NOW)?.label).toBe('Last 7 days')
    expect(pagePresetFor(presets, '2026-10-19', '2026-10-26', NOW)?.label).toBe('Last week')
    expect(pagePresetFor(presets, '2026-10-12', '2026-10-19', NOW)).toBeNull()
    expect(pagePresetFor(presets, 'now-7d', 'now-1d', NOW)).toBeNull()
  })

  it("won't make a page preset of a range that isn't one", () => {
    expect(() => pagePreset('now-2d')).toThrow()
  })
})

describe('bare-date ranges', () => {
  it('names them by their UTC days, since the API reads a date as UTC midnight', () => {
    expect(rangeLabel('2026-10-19', '2026-10-26', NOW)).toBe('Oct 19 – Oct 25 UTC')
    expect(rangeLabel('2026-10-19', '2026-10-20', NOW)).toBe('Oct 19 UTC')
    expect(rangeLabel('2025-12-29', '2026-01-05', NOW)).toBe('Dec 29, 2025 – Jan 4 UTC')
  })
})
