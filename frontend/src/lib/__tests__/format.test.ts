import { afterEach, beforeEach, describe, it, expect, vi } from 'vitest'
import dayjs from 'dayjs'
import { asSentence, formatCountOf, formatNames, formatRelativeTime, formatTimestampFull, localInputToIso } from '../format'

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

describe('formatDayHeading', () => {
  it('names today and yesterday, then the date', async () => {
    const { formatDayHeading } = await import('../format')
    const now = new Date(2026, 9, 29, 15, 0)
    expect(formatDayHeading(new Date(2026, 9, 29, 9, 5).toISOString(), now)).toBe('Today · Thu 29 Oct')
    expect(formatDayHeading(new Date(2026, 9, 28, 23, 0).toISOString(), now)).toBe('Yesterday · Wed 28 Oct')
    expect(formatDayHeading(new Date(2026, 9, 26, 1, 0).toISOString(), now)).toBe('Mon 26 Oct')
    expect(formatDayHeading(new Date(2025, 9, 26, 1, 0).toISOString(), now)).toBe('Sun 26 Oct 2025')
    expect(formatDayHeading(null, now)).toBe('—')
  })
})

describe('formatTimestampFull', () => {
  afterEach(() => {
    vi.useRealTimers()
  })

  it('shows a dash for no time, never the current one', () => {
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(new Date('2026-11-11T13:00:00Z'))
    // dayjs(undefined) is now, and dayjs('') "Invalid Date"
    expect(formatTimestampFull(undefined)).toBe('—')
    expect(formatTimestampFull(null)).toBe('—')
    expect(formatTimestampFull('')).toBe('—')
    expect(formatTimestampFull('not a time')).toBe('—')
  })

  it('reads the times ingest writes, to the microsecond or the nanosecond, as the same moment', () => {
    // Built in local time and read back in it, so this passes in any time zone
    const at = new Date('2026-11-10T09:00:01.500Z')
    const local = `${at.toLocaleString('en-US', { month: 'short' })} ${at.getDate()}, ${at.getHours() % 12 || 12}:${String(at.getMinutes()).padStart(2, '0')}:01 ${at.getHours() < 12 ? 'AM' : 'PM'}`
    expect(formatTimestampFull('2026-11-10T09:00:01.500Z')).toBe(local)
    expect(formatTimestampFull('2026-11-10T09:00:01.500000+00:00')).toBe(local)
    expect(formatTimestampFull('2026-11-10T09:00:01.500000123+00:00')).toBe(local)
    expect(formatTimestampFull('2026-11-10T09:00:01+00:00')).toBe(local)
  })
})

describe('formatTarget', () => {
  it('shows a target exactly as set, without trailing zeros', async () => {
    const { formatTarget } = await import('../format')
    expect(formatTarget('availability', 0.999)).toBe('99.9%')
    expect(formatTarget('availability', 0.9831)).toBe('98.31%')
    expect(formatTarget('availability', 0.99999)).toBe('99.999%')
    expect(formatTarget('latency', 725)).toBe('725 ms')
    expect(formatTarget('latency', 0.33)).toBe('0.33 ms')
  })
})

describe('formatSloTarget', () => {
  it('reads availability as a percentage and latency as milliseconds', async () => {
    const { formatSloTarget } = await import('../format')
    expect(formatSloTarget('availability', 0.999)).toBe('99.90%')
    expect(formatSloTarget('availability', 0.9995)).toBe('99.95%')
    expect(formatSloTarget('availability', 0.99999)).toBe('99.999%')
    expect(formatSloTarget('availability', 1)).toBe('100.00%')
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
    expect(formatMs(12_400)).toBe('12.4 s')
    expect(formatMs(null)).toBe('—')
    expect(formatMs(undefined)).toBe('—')
    expect(formatMs(Number.NaN)).toBe('—')
  })

  it('keeps one decimal from 10 s to a minute, and drops a ".0"', async () => {
    const { formatMs } = await import('../format')
    expect(formatMs(10_683)).toBe('10.7 s')
    expect(formatMs(10_501)).toBe('10.5 s')
    expect(formatMs(59_949)).toBe('59.9 s')
    // A whole number of seconds reads whole, so a threshold of 10 s still reads "10 s"
    expect(formatMs(10_000)).toBe('10 s')
    expect(formatMs(10_049)).toBe('10 s')
    expect(formatMs(21_000)).toBe('21 s')
  })

  it('leaves under 10 s and from a minute as they were, where rounding meets them included', async () => {
    const { formatMs } = await import('../format')
    expect(formatMs(9_949)).toBe('9.9 s')
    expect(formatMs(9_950)).toBe('10 s')
    expect(formatMs(9_999)).toBe('10 s')
    // Rounding up to a minute reads as a minute does: never "60.0 s"
    expect(formatMs(59_950)).toBe('60 s')
    expect(formatMs(59_960)).toBe('60 s')
    expect(formatMs(60_000)).toBe('60 s')
    expect(formatMs(75_400)).toBe('75 s')
    expect(formatMs(125_600)).toBe('126 s')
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

describe('formatDataSpan', () => {
  it('reads minutes, hours, then days and hours, as formatHours does', async () => {
    const { formatDataSpan } = await import('../format')
    expect(formatDataSpan(0.75)).toBe('45 min')
    expect(formatDataSpan(18.2)).toBe('18 h')
    expect(formatDataSpan(180)).toBe('7 d 12 h')
    expect(formatDataSpan(48)).toBe('2 d')
  })
})

describe('formatHours without a value', () => {
  it('shows a dash rather than a made-up duration', async () => {
    const { formatDataSpan, formatHours } = await import('../format')
    for (const format of [formatHours, formatDataSpan]) {
      expect(format(null)).toBe('—')
      expect(format(undefined)).toBe('—')
      expect(format(Number.NaN)).toBe('—')
      expect(format(-2)).toBe('—')
    }
  })
})

// Spans of data round down at every unit; figures said with "about" keep rounding; neither carries
// into "60 min" or "9 d 24 h"
describe('formatHours and formatDataSpan at each unit boundary', () => {
  const S = 1 / 3600
  const M = 1 / 60
  it.each([
    // span, rounded (formatHours), rounded down (formatDataSpan)
    ['59 s', 59 * S, '1 min', '1 min'],
    ['59 min 40 s', 59 * M + 40 * S, '1 h', '59 min'],
    ['59 min 59 s', 59 * M + 59 * S, '1 h', '59 min'],
    ['1 h', 1, '1 h', '1 h'],
    ['23 h 40 min', 23 + 40 * M, '24 h', '23 h'],
    ['23 h 59 min', 23 + 59 * M, '24 h', '23 h'],
    ['24 h', 24, '24 h', '24 h'],
    ['47 h 40 min', 47 + 40 * M, '2 d', '47 h'],
    ['48 h', 48, '2 d', '2 d'],
    ['9 d 23 h 40 min', 9 * 24 + 23 + 40 * M, '10 d', '9 d 23 h'],
    ['9 d 23 h 59 min', 9 * 24 + 23 + 59 * M, '10 d', '9 d 23 h'],
    ['10 d', 240, '10 d', '10 d'],
  ])('%s', async (_, hours, rounded, down) => {
    const { formatDataSpan, formatHours } = await import('../format')
    expect(formatHours(hours)).toBe(rounded)
    expect(formatDataSpan(hours)).toBe(down)
  })

  it('never shows less than 1 min', async () => {
    const { formatDataSpan, formatHours } = await import('../format')
    for (const hours of [0, 1 * (1 / 3600), 0.0001, 29 / 3600, 31 / 3600]) {
      expect(formatHours(hours)).toBe('1 min')
      expect(formatDataSpan(hours)).toBe('1 min')
    }
  })

  it('takes the total to its unit before splitting off days, so a carry reads as the next unit', async () => {
    const { formatHours } = await import('../format')
    // Before: "60 min", "48 h", "9 d 24 h"
    expect(formatHours(59.5 / 60)).toBe('1 h')
    expect(formatHours(47.5)).toBe('2 d')
    expect(formatHours(9 * 24 + 23.5)).toBe('10 d')
    // Unchanged away from a carry
    expect(formatHours(180.5)).toBe('7 d 13 h')
    expect(formatHours(59.4 / 60)).toBe('59 min')
  })

  it("reads the server's data_hours as the minutes and hours it holds", async () => {
    const { formatDataSpan } = await import('../format')
    // data_hours comes to 0.0001 h at every age, rounded down
    expect(formatDataSpan(0.0194)).toBe('1 min')
    expect(formatDataSpan(0.05)).toBe('3 min')
    expect(formatDataSpan(0.9944)).toBe('59 min')
    expect(formatDataSpan(0.9999)).toBe('59 min')
    expect(formatDataSpan(1.0333)).toBe('1 h')
    expect(formatDataSpan(5.95)).toBe('5 h')
    expect(formatDataSpan(23.6666)).toBe('23 h')
    expect(formatDataSpan(23.7)).toBe('23 h')
    expect(formatDataSpan(23.9999)).toBe('23 h')
    expect(formatDataSpan(108)).toBe('4 d 12 h')
    expect(formatDataSpan(225.6)).toBe('9 d 9 h')
    expect(formatDataSpan(239.95)).toBe('9 d 23 h')
    expect(formatDataSpan(239.9997)).toBe('9 d 23 h')
  })

  it('reads a whole minute as that minute, for every span under an hour the server or the Report gives it', async () => {
    const { formatDataSpan } = await import('../format')
    // Rounding down would read a value a hair under a whole minute as the minute before. Under an hour, data_hours
    // comes to 0.0001 h, and the Report divides whole milliseconds by 3,600,000: none of them lands under the
    // minute it holds. The minutes wanted are worked out in whole numbers.
    const misread: string[] = []
    for (let n = 1; n < 10_000; n++) {
      const minutes = (n * 60 - ((n * 60) % 10_000)) / 10_000
      const got = formatDataSpan(n / 10_000)
      if (got !== `${Math.max(1, minutes)} min`) misread.push(`${n / 10_000} h: ${got}`)
    }
    for (let m = 1; m < 60; m++) {
      const got = formatDataSpan((m * 60_000) / 3_600_000)
      if (got !== `${m} min`) misread.push(`${m} min of milliseconds: ${got}`)
    }
    expect(misread).toEqual([])
  })
})

// An SLI is rounded once, from the raw counts, through one helper the drill-down and the SLO page share
describe('formatSli', () => {
  it('rounds the SLI once from its counts: 12,159 bad of 797,314 reads 98.48%, not the 98.47% of the API’s 0.98475 rounded again', async () => {
    const { formatPercent, formatSli } = await import('../format')
    expect(formatSli({ bad: 12_159, total: 797_314 })).toBe('98.48%')
    // What the panel and the SLO page read before: the API's six places, rounded again in floating point
    expect(formatPercent(0.98475)).toBe('98.47%')
    expect(formatSli({ bad: 402, total: 1812 })).toBe('77.81%')
    expect(formatSli({ bad: 41, total: 1800 })).toBe('97.72%')
  })

  it('rounds a half up, exactly, where rounding the counts’ fraction in floating point reads it down', async () => {
    const { formatPercent, formatSli } = await import('../format')
    // 3 bad of 4,000 is exactly 99.925%, and 63 of 160 exactly 60.625%: formatPercent of the fraction, rounded once in
    // floating point, reads each half down
    expect(formatSli({ bad: 3, total: 4000 })).toBe('99.93%')
    expect(formatPercent(1 - 3 / 4000)).toBe('99.92%')
    expect(formatSli({ bad: 63, total: 160 })).toBe('60.63%')
    expect(formatPercent(1 - 63 / 160)).toBe('60.62%')
    // 323 of 800 is exactly 59.625%, which reads 59.62% however it's rounded in floating point, Math.round included
    expect(formatSli({ bad: 323, total: 800 })).toBe('59.63%')
    expect(formatPercent(1 - 323 / 800)).toBe('59.62%')
    expect((Math.round((1 - 323 / 800) * 10_000) / 100).toFixed(2)).toBe('59.62')
    // Halves floating point happens to get right read the same: 1, 3 and 5 bad of 800, 99.875%, 99.625%, 99.375%
    expect(formatSli({ bad: 1, total: 800 })).toBe('99.88%')
    expect(formatSli({ bad: 3, total: 800 })).toBe('99.63%')
    expect(formatSli({ bad: 5, total: 800 })).toBe('99.38%')
    // 1 bad of 40: 97.5%, half way at one place; 1 of 8: 87.5%, at none
    expect(formatSli({ bad: 1, total: 40 }, 1)).toBe('97.5%')
    expect(formatSli({ bad: 1, total: 8 }, 0)).toBe('88%')
    // A sampled count's fraction is counted exactly too: 0.5 bad of 400 is 99.875%
    expect(formatSli({ bad: 0.5, total: 400 })).toBe('99.88%')
    // 98.475055%, and 98.474974%: either side of the half, by a fraction of a request
    expect(formatSli({ bad: 12_158.6, total: 797_314 })).toBe('98.48%')
    expect(formatSli({ bad: 12_159.25, total: 797_314.5 })).toBe('98.47%')
  })

  it('near 100% and near 0%: never a perfect 100% or a clean 0% while some are bad and some good', async () => {
    const { formatSli } = await import('../format')
    // 99.995%, half way to 100%, and 99.9999%: some bad
    expect(formatSli({ bad: 1, total: 20_000 })).toBe('>99.99%')
    expect(formatSli({ bad: 1, total: 1_000_000 })).toBe('>99.99%')
    // 99.99499995%: under the half
    expect(formatSli({ bad: 1001, total: 20_000_000 })).toBe('99.99%')
    expect(formatSli({ bad: 0, total: 1_000_000 })).toBe('100.00%')
    expect(formatSli({ bad: 999_999, total: 1_000_000 })).toBe('<0.01%')
    expect(formatSli({ bad: 1_000_000, total: 1_000_000 })).toBe('0.00%')
    expect(formatSli({ bad: 1, total: 1000 }, 1)).toBe('99.9%')
    expect(formatSli({ bad: 1, total: 100_000 }, 1)).toBe('>99.9%')
  })

  it('shows a dash with no requests', async () => {
    const { formatSli } = await import('../format')
    expect(formatSli({ bad: 0, total: 0, sli: null })).toBe('—')
    expect(formatSli({ bad: 0, total: 0 })).toBe('—')
    expect(formatSli({ bad: null, total: null, sli: null })).toBe('—')
    expect(formatSli({})).toBe('—')
  })

  it('with no counts, as a budget measured before it kept them, reads the SLI the API gives', async () => {
    const { formatSli } = await import('../format')
    expect(formatSli({ bad: null, total: null, sli: 0.9867 })).toBe('98.67%')
    expect(formatSli({ sli: 0.9947 })).toBe('99.47%')
    expect(formatSli({ bad: Number.NaN, total: 100, sli: 0.99 })).toBe('99.00%')
    // The counts, where there are any, over the SLI
    expect(formatSli({ bad: 12_159, total: 797_314, sli: 0.98475 })).toBe('98.48%')
  })
})

describe('formatPercent', () => {
  it('reads a fraction as a percentage, two decimals by default', async () => {
    const { formatPercent } = await import('../format')
    expect(formatPercent(0.9947)).toBe('99.47%')
    expect(formatPercent(0.5)).toBe('50.00%')
    expect(formatPercent(0.12345, 1)).toBe('12.3%')
    expect(formatPercent(0.9947, 0)).toBe('99%')
    expect(formatPercent(1)).toBe('100.00%')
    expect(formatPercent(0)).toBe('0.00%')
  })

  it('never rounds to a perfect 100% or a clean 0%', async () => {
    const { formatPercent } = await import('../format')
    expect(formatPercent(0.999999)).toBe('>99.99%')
    expect(formatPercent(0.000001)).toBe('<0.01%')
    expect(formatPercent(0.9999, 1)).toBe('>99.9%')
    expect(formatPercent(-0.000001)).toBe('0.00%')
  })

  it('shows a dash for no value', async () => {
    const { formatPercent } = await import('../format')
    expect(formatPercent(null)).toBe('—')
    expect(formatPercent(undefined)).toBe('—')
    expect(formatPercent(Number.NaN)).toBe('—')
  })
})

describe('formatCount', () => {
  it('shortens with k, M and B, at most three figures', async () => {
    const { formatCount } = await import('../format')
    expect(formatCount(0)).toBe('0')
    expect(formatCount(950)).toBe('950')
    expect(formatCount(1000)).toBe('1k')
    expect(formatCount(12_400)).toBe('12.4k')
    expect(formatCount(125_000)).toBe('125k')
    expect(formatCount(1_200_000)).toBe('1.2M')
    expect(formatCount(3_400_000_000)).toBe('3.4B')
  })

  it('moves up a unit when rounding reaches it', async () => {
    const { formatCount } = await import('../format')
    expect(formatCount(999_960)).toBe('1M')
    expect(formatCount(99_960)).toBe('100k')
    expect(formatCount(999.6)).toBe('1k')
  })

  it('shows a dash for no value', async () => {
    const { formatCount } = await import('../format')
    expect(formatCount(null)).toBe('—')
    expect(formatCount(undefined)).toBe('—')
  })
})

describe('formatRate', () => {
  it('picks the unit that reads best', async () => {
    const { formatRate } = await import('../format')
    expect(formatRate(12.44)).toBe('12.4/s')
    expect(formatRate(1218.76)).toBe('1.2k/s')
    expect(formatRate(250)).toBe('250/s')
    expect(formatRate(1)).toBe('1/s')
    expect(formatRate(3.2 / 60)).toBe('3.2/min')
    expect(formatRate(4.5 / 3600)).toBe('4.5/h')
    expect(formatRate(0.01 / 3600)).toBe('<0.1/h')
    expect(formatRate(0)).toBe('0/s')
  })

  it('shows a dash for no value', async () => {
    const { formatRate } = await import('../format')
    expect(formatRate(null)).toBe('—')
    expect(formatRate(undefined)).toBe('—')
    expect(formatRate(-1)).toBe('—')
  })
})

describe('formatRequests', () => {
  it('counts requests too few to be a rate, and gives a rate from the threshold on', async () => {
    const { formatRate, formatRequests, MIN_RATE_REQUESTS } = await import('../format')
    expect(MIN_RATE_REQUESTS).toBe(50)
    expect(formatRequests(1 / 420, 1)).toBe('1 request')
    expect(formatRequests(1 / 3600, 1)).toBe('1 request')
    expect(formatRequests(3 / 3600, 3)).toBe('3 requests')
    expect(formatRequests(0, 0)).toBe('0 requests')
    expect(formatRequests(49 / 3600, 49)).toBe('49 requests')
    expect(formatRequests(50 / 3600, 50)).toBe('50/h')
    // Sampling weights can sum to a fraction: the count is rounded before it meets the threshold
    expect(formatRequests(49.4 / 3600, 49.4)).toBe('49 requests')
    expect(formatRequests(49.6 / 3600, 49.6)).toBe(formatRate(49.6 / 3600))
    expect(formatRequests(9, 32_400)).toBe('9/s')
  })

  it('reads the rate alone when the count is unknown', async () => {
    const { formatRequests } = await import('../format')
    expect(formatRequests(1 / 420, null)).toBe('8.6/h')
    expect(formatRequests(1 / 420, undefined)).toBe('8.6/h')
    expect(formatRequests(null, null)).toBe('—')
  })
})

describe('formatBurn', () => {
  it('reads a burn rate as a multiple, fewer decimals as it grows', async () => {
    const { formatBurn } = await import('../format')
    expect(formatBurn(0.1734)).toBe('0.17×')
    expect(formatBurn(6.24)).toBe('6.2×')
    expect(formatBurn(12.4)).toBe('12×')
    expect(formatBurn(1)).toBe('1×')
    // Near the sustainable rate the second decimal matters: 1.03× isn't 1×
    expect(formatBurn(1.03)).toBe('1.03×')
    expect(formatBurn(1.5)).toBe('1.5×')
    expect(formatBurn(1.999)).toBe('2×')
    expect(formatBurn(2.04)).toBe('2×')
    expect(formatBurn(9.94)).toBe('9.9×')
    expect(formatBurn(9.95)).toBe('10×')
    expect(formatBurn(0)).toBe('0×')
    expect(formatBurn(0.002)).toBe('<0.01×')
  })

  it('shows a dash for no value', async () => {
    const { formatBurn } = await import('../format')
    expect(formatBurn(null)).toBe('—')
    expect(formatBurn(undefined)).toBe('—')
    expect(formatBurn(Number.NaN)).toBe('—')
  })
})

// Times are built in local time and read back as local clock time, so these
// pass in any time zone.
const local = (y: number, mo: number, d: number, h: number, mi: number) =>
  new Date(y, mo - 1, d, h, mi).toISOString()

describe('formatWhen', () => {
  const now = new Date(2026, 9, 29, 15, 30) // Thu 29 Oct 2026, 15:30 local

  it('says how long ago, then the clock time', async () => {
    const { formatWhen } = await import('../format')
    expect(formatWhen(local(2026, 10, 29, 15, 30), now)).toBe('just now · 15:30')
    expect(formatWhen(local(2026, 10, 29, 15, 27), now)).toBe('3 min ago · 15:27')
    expect(formatWhen(local(2026, 10, 29, 9, 15), now)).toBe('6 h ago · 09:15')
    expect(formatWhen(local(2026, 10, 28, 9, 15), now)).toBe('yesterday · 09:15')
    expect(formatWhen(local(2026, 10, 21, 14, 2), now)).toBe('21 Oct · 14:02')
    expect(formatWhen(local(2025, 10, 21, 14, 2), now)).toBe('21 Oct 2025')
  })

  it('reads future times forward', async () => {
    const { formatWhen } = await import('../format')
    expect(formatWhen(local(2026, 10, 29, 15, 35), now)).toBe('in 5 min · 15:35')
    expect(formatWhen(local(2026, 10, 29, 18, 0), now)).toBe('in 2 h · 18:00')
    expect(formatWhen(local(2026, 10, 30, 9, 0), now)).toBe('tomorrow · 09:00')
    expect(formatWhen(local(2026, 11, 2, 9, 0), now)).toBe('2 Nov · 09:00')
  })

  it('says yesterday across a new year, not the full date', async () => {
    const { formatWhen } = await import('../format')
    const newYear = new Date(2027, 0, 1, 0, 30)
    expect(formatWhen(local(2026, 12, 31, 23, 50), newYear)).toBe('40 min ago · 23:50')
    expect(formatWhen(local(2026, 12, 31, 9, 0), newYear)).toBe('yesterday · 09:00')
  })

  it('shows a dash for no time', async () => {
    const { formatWhen } = await import('../format')
    expect(formatWhen(null, now)).toBe('—')
    expect(formatWhen('', now)).toBe('—')
    expect(formatWhen('not a date', now)).toBe('—')
  })
})

describe('formatSince', () => {
  const now = new Date(2026, 9, 29, 15, 30) // Thu 29 Oct 2026, 15:30 local

  it('says when the status began, then for how long', async () => {
    const { formatSince } = await import('../format')
    expect(formatSince(local(2026, 10, 29, 14, 43), now)).toBe('since 14:43 (47 min)')
    expect(formatSince(local(2026, 10, 28, 9, 15), now)).toBe('since yesterday 09:15 (30 h)')
    expect(formatSince(local(2026, 10, 21, 14, 2), now)).toBe('since 21 Oct, 14:02 (8 days)')
    expect(formatSince(local(2025, 10, 21, 14, 2), now)).toBe('since 21 Oct 2025 (373 days)')
  })

  it('shows a dash for no time', async () => {
    const { formatSince } = await import('../format')
    expect(formatSince(null, now)).toBe('—')
    expect(formatSince('not a date', now)).toBe('—')
  })
})

describe('formatHistorySpan', () => {
  const now = new Date(2026, 10, 1, 12)

  it('says how much history there is and the day it starts', async () => {
    const { formatHistorySpan } = await import('../format')
    expect(formatHistorySpan(new Date(2026, 9, 23, 12).toISOString(), now)).toBe('9 days, since 23 Oct')
    expect(formatHistorySpan(new Date(2026, 9, 28, 0).toISOString(), now)).toBe('4.5 days, since 28 Oct')
    expect(formatHistorySpan(new Date(2026, 10, 1, 9).toISOString(), now)).toBe('3 hours, since 1 Nov')
  })

  it('names the year when it starts in another one', async () => {
    const { formatHistorySpan } = await import('../format')
    expect(formatHistorySpan(new Date(2025, 11, 2, 12).toISOString(), now)).toBe('334 days, since 2 Dec 2025')
  })

  it('gives nothing for no time or a bad one', async () => {
    const { formatHistorySpan } = await import('../format')
    expect(formatHistorySpan(null, now)).toBeNull()
    expect(formatHistorySpan(undefined, now)).toBeNull()
    expect(formatHistorySpan('not a time', now)).toBeNull()
  })
})

describe('formatCoverage', () => {
  const now = new Date('2026-10-29T12:00:00Z')
  const ago = (hours: number) => new Date(now.getTime() - hours * 3_600_000).toISOString()

  it('states short history in days, with why', async () => {
    const { formatCoverage } = await import('../format')
    expect(formatCoverage(ago(4.5 * 24), 30, now)).toEqual({
      text: 'Measured over the last 4.5 of 30 days',
      explanation: "The telemetry store holds 4.5 days of history for this SLO. Older requests aren't counted.",
    })
    expect(formatCoverage(ago(7 * 24), 30, now)?.text).toBe('Measured over the last 7 of 30 days')
    expect(formatCoverage(ago(12.3 * 24), 30, now)?.text).toBe('Measured over the last 12 of 30 days')
  })

  it('says hours under a day, and one day as "1 day"', async () => {
    const { formatCoverage } = await import('../format')
    expect(formatCoverage(ago(18.2), 30, now)).toEqual({
      text: 'Measured over the last 18 hours of 30 days',
      explanation: "The telemetry store holds 18 hours of history for this SLO. Older requests aren't counted.",
    })
    expect(formatCoverage(ago(23.7), 30, now)?.explanation).toContain('holds 1 day of history')
    expect(formatCoverage(ago(1), 7, now)?.text).toBe('Measured over the last 1 hour of 7 days')
    expect(formatCoverage(ago(0.25), 7, now)?.text).toBe('Measured over the last 15 minutes of 7 days')
  })

  it('has no line when the history covers the window', async () => {
    const { formatCoverage } = await import('../format')
    expect(formatCoverage(null, 30, now)).toBeNull()
    expect(formatCoverage(undefined, 30, now)).toBeNull()
    expect(formatCoverage(ago(31 * 24), 30, now)).toBeNull()
    // 29.98 days reads "30 of 30": nothing worth saying
    expect(formatCoverage(ago(29.98 * 24), 30, now)).toBeNull()
    expect(formatCoverage('not a date', 30, now)).toBeNull()
  })
})

describe('formatCountOf', () => {
  it('names what it counts, in the singular for one, with the compact count', () => {
    expect(formatCountOf(1, 'service')).toBe('1 service')
    expect(formatCountOf(3, 'SLO')).toBe('3 SLOs')
    expect(formatCountOf(1234, 'service')).toBe('1.2k services')
    expect(formatCountOf(2, 'more', 'more')).toBe('2 more')
  })
})

describe('formatNames', () => {
  it('reads as a sentence', () => {
    expect(formatNames([])).toBe('')
    expect(formatNames(['checkout'])).toBe('checkout')
    expect(formatNames(['checkout', 'search'])).toBe('checkout and search')
    expect(formatNames(['a', 'b', 'c'])).toBe('a, b and c')
  })

  it('counts the rest, including names a capped list left out', () => {
    expect(formatNames(['a', 'b', 'c', 'd', 'e'])).toBe('a, b, c and 2 more')
    // The server lists 10 of 15 services: "and 12 more", not "and 7 more"
    expect(formatNames(['a', 'b', 'c', 'd', 'e', 'f', 'g', 'h', 'i', 'j'], { total: 15 })).toBe('a, b, c and 12 more')
    expect(formatNames(['a', 'b'], { total: 4 })).toBe('a, b and 2 more')
  })
})

describe('asSentence', () => {
  it('ends a server’s sentence in one stop, and leaves the rest as written', () => {
    expect(asSentence('OpenAI rejected the API key')).toBe('OpenAI rejected the API key.')
    expect(asSentence('OpenAI rejected the API key.')).toBe('OpenAI rejected the API key.')
    expect(asSentence('Still failing?')).toBe('Still failing?')
  })
})

describe('formatRelativeTime never rounds up to the next unit', () => {
  // Under an hour reads in minutes ("51 minutes ago"), under a day in hours, then days
  const NOW = new Date(2026, 10, 11, 12, 0).getTime() // Wed 11 Nov 2026, 12:00 local
  const S = 1000
  const MIN = 60 * S
  const H = 60 * MIN
  const DAY = 24 * H
  const ago = (ms: number) => new Date(NOW - ms).toISOString()
  /**
   * `ms` short of a whole number of calendar days, months or years before NOW, as dayjs counts them. A day on the
   * calendar is 23 or 25 hours across a summer-time change, so these rows read the same in every time zone.
   */
  const before = (n: number, unit: 'day' | 'month' | 'year', ms = 0) =>
    new Date(dayjs(NOW).subtract(n, unit).valueOf() + ms).toISOString()

  beforeEach(() => vi.useFakeTimers({ toFake: ['Date'], now: NOW }))
  afterEach(() => vi.useRealTimers())

  it.each([
    ['29 s', 'just now', 29 * S],
    ['45 s', 'a few seconds ago', 45 * S],
    ['59 s', 'a few seconds ago', 59 * S + 999],
    ['60 s', 'a minute ago', 60 * S],
    ['89 s', 'a minute ago', 89 * S],
    ['90 s', 'a minute ago', 90 * S],
    ['1 min 59 s', 'a minute ago', 2 * MIN - S],
    ['2 min', '2 minutes ago', 2 * MIN],
    ['51 min', '51 minutes ago', 51 * MIN],
    ['59 min', '59 minutes ago', 59 * MIN],
    ['59 min 59 s', '59 minutes ago', H - S],
    ['60 min', 'an hour ago', H],
    ['90 min', 'an hour ago', 90 * MIN],
    ['1 h 59 min', 'an hour ago', 2 * H - MIN],
    ['2 h', '2 hours ago', 2 * H],
    ['23 h 59 min', '23 hours ago', DAY - MIN],
    ['24 h', 'a day ago', DAY],
    ['36 h', 'a day ago', 36 * H],
    ['47 h 59 min', 'a day ago', 2 * DAY - MIN],
    ['48 h', '2 days ago', 2 * DAY],
  ])('%s ago reads "%s"', (_, text, ms) => {
    expect(formatRelativeTime(ago(ms))).toBe(text)
  })

  it.each([
    ['26 days', '26 days ago', 26, 'day', 0],
    ['30 days', '30 days ago', 30, 'day', 0],
    ['31 days', 'a month ago', 31, 'day', 0],
    ['45 days', 'a month ago', 45, 'day', 0],
    ['a minute short of 2 months', 'a month ago', 2, 'month', MIN],
    ['2 months', '2 months ago', 2, 'month', 0],
    ['a minute short of a year', '11 months ago', 1, 'year', MIN],
    ['a year', 'a year ago', 1, 'year', 0],
    ['a minute short of 2 years', 'a year ago', 2, 'year', MIN],
    ['2 years', '2 years ago', 2, 'year', 0],
  ] as const)('%s ago reads "%s", in calendar days, months and years as dayjs counts them', (_, text, n, unit, short) => {
    expect(formatRelativeTime(before(n, unit, short))).toBe(text)
  })

  it.each([
    ['51 min', 'in 51 minutes', 51 * MIN],
    ['90 min', 'in an hour', 90 * MIN],
    ['23 h 59 min', 'in 23 hours', DAY - MIN],
    ['47 h 59 min', 'in a day', 2 * DAY - MIN],
  ])('reads a time %s ahead the same way, "%s"', (_, text, ms) => {
    expect(dayjs(NOW + ms).fromNow()).toBe(text)
  })

  it('reads the same where a page asks dayjs from now to a time', () => {
    expect(dayjs().to(dayjs(ago(51 * MIN)))).toBe('51 minutes ago')
    expect(dayjs().to(dayjs(ago(DAY - MIN)))).toBe('23 hours ago')
  })
})
