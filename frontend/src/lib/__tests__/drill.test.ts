import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest'
import { chartBuckets, wholeDays } from '@/ui/timeBuckets'

const { toastDone, toastFailed } = vi.hoisted(() => ({ toastDone: vi.fn(), toastFailed: vi.fn() }))
vi.mock('@/ui/toast', () => ({ toastDone, toastFailed }))

import {
  apportion,
  chartPin,
  clockText,
  copyDrillLink,
  dateText,
  drillLink,
  drillTime,
  laterStartLists,
  listCut,
  listStartText,
  listTracesLink,
  moveSelection,
  nothingToList,
  pickedBars,
  readDrill,
  sameCount,
  selectionUnit,
  snapSelection,
  spanEnds,
  tracesHref,
  writeDrill,
  zoomGivesShorter,
} from '../drill'
import {
  NBSP,
  NO_STATUS_CODE,
  NO_TRACE_KEPT_ROW,
  SO_FAR,
  THIS_SLO,
  TRACES_EXPIRED_ROW,
  activityStops,
  allOf,
  bandBetween,
  bandOver,
  badWords,
  byTimeHeading,
  deployedWhere,
  keptFor,
  lengthWords,
  listReach,
  listStops,
  listStopsBucket,
  mostAt,
  mostOn,
  noDeploys,
  noDeploysToNow,
  noKeptTrace,
  notListedRow,
  nothingRecorded,
  nothingRecordedToNow,
  ofRequests,
  olderActivityFrom,
  olderActivityNone,
  onlySomeKept,
  otherOperations,
  raisedBefore,
  rowStatus,
  statusLabel,
  statusOk,
  tooManyToList,
  tooManyToListBucket,
  tooManyToSort,
  tooManyToSortBucket,
  tracesExpired,
  tracesPartlyExpired,
  underCell,
  withUnit,
} from '../drillWords'
import { formatMs } from '../format'
import { thresholdText } from '@/components/slo/sloText'

const Q = 15 * 60_000
const T = Date.UTC(2026, 10, 12, 14, 15)
// 14:15 to 16:02:13: eight quarter hours, the last one (16:00) still filling up
const AS_OF = Date.UTC(2026, 10, 12, 16, 2, 13, 418)
const buckets = chartBuckets({ series: [], from: T, to: AS_OF, bucketMs: Q })
const at = (quarters: number) => T + quarters * Q

describe('the drill in the URL', () => {
  it('reads the chart and both ends', () => {
    const params = new URLSearchParams('from=now-24h&drill=errors&dfrom=2026-11-12T14:15:00Z&dto=2026-11-12T15:00:00Z')
    expect(readDrill(params)).toEqual({ chart: 'errors', from: at(0), to: at(3) })
  })

  it('reads an end with an offset or milliseconds as the same instant', () => {
    const params = new URLSearchParams({ drill: 'errors', dfrom: '2026-11-12T15:15:00+01:00', dto: '2026-11-12T14:30:00.000Z' })
    expect(readDrill(params)).toEqual({ chart: 'errors', from: at(0), to: at(1) })
  })

  it('names nothing when a part is missing, unreadable, relative or backwards', () => {
    for (const search of [
      '',
      'drill=errors',
      'drill=errors&dfrom=2026-11-12T14:15:00Z',
      'drill=&dfrom=2026-11-12T14:15:00Z&dto=2026-11-12T15:00:00Z',
      'drill=errors&dfrom=yesterday&dto=2026-11-12T15:00:00Z',
      'drill=errors&dfrom=now-1h&dto=now',
      'drill=errors&dfrom=2026-11-12T14:15:00&dto=2026-11-12T15:00:00Z',
      'drill=errors&dfrom=2026-11-12T15:00:00Z&dto=2026-11-12T14:15:00Z',
      'drill=errors&dfrom=2026-11-12T15:00:00Z&dto=2026-11-12T15:00:00Z',
    ]) {
      expect(readDrill(new URLSearchParams(search)), search).toBeNull()
    }
  })

  it('writes UTC times, to the millisecond only when there is one, beside the page params', () => {
    const params = writeDrill(new URLSearchParams('from=now-24h&to=now'), { chart: 'errors', from: at(0), to: AS_OF })
    expect(params.toString()).toBe('from=now-24h&to=now&drill=errors&dfrom=2026-11-12T14%3A15%3A00Z&dto=2026-11-12T16%3A02%3A13.418Z')
    expect(readDrill(params)).toEqual({ chart: 'errors', from: at(0), to: AS_OF })
    expect(drillTime(at(3))).toBe('2026-11-12T15:00:00Z')
  })

  it('takes the drill out and leaves the rest', () => {
    const params = writeDrill(new URLSearchParams('from=now-24h&drill=errors&dfrom=x&dto=y&tab=1'), null)
    expect(params.toString()).toBe('from=now-24h&tab=1')
  })
})

describe('Zoom page to this, on one bucket', () => {
  // The chart's now, and how long a bucket is: the page zoomed to a bucket reads the bucket's own length
  const asOf = Date.parse('2026-11-12T16:02:13.418Z')
  const M = 60_000
  const H = 60 * M
  const D = 24 * H

  it('gives shorter buckets unless the bucket is already as short as the store reads from its start', () => {
    const cases: [bucket: string, from: number, step: number, shorter: boolean][] = [
      // Within 7 days the store reads minutes: a range of 5 min, 15 min or an hour reads them, 6 h reads 5 min, a day 15 min
      ['1 min', asOf - 2 * M, M, false],
      ['5 min', asOf - H, 5 * M, true],
      ['15 min', asOf - D, 15 * M, true],
      ['1 h', asOf - 3 * D, H, true],
      ['6 h', asOf - 5 * D, 6 * H, true],
      ['1 day', asOf - 6 * D, D, true],
      // Starting more than 7 days back it reads whole hours: an hour reads one, 6 h and a day still read hours
      ['1 h, 8 days back', asOf - 8 * D, H, false],
      ['6 h, 20 days back', asOf - 20 * D, 6 * H, true],
      ['1 day, 80 days back', asOf - 80 * D, D, true],
    ]
    for (const [bucket, from, step, shorter] of cases) expect(zoomGivesShorter(from, step, asOf), bucket).toBe(shorter)
  })

  it('reads minutes from exactly 7 days back, and hours before that', () => {
    expect(zoomGivesShorter(asOf - 7 * D, H, asOf)).toBe(true)
    expect(zoomGivesShorter(asOf - 7 * D - 1, H, asOf)).toBe(false)
  })
})

describe('What the agents did at 100 rows: a later start lists the first row left out', () => {
  // The chart's 15 min buckets from 14:15, the last one (16:00) still filling up at its now
  const grid = { from: T, to: AS_OF, stepMs: Q }
  const S = 1000
  /** A time as the API gives it, to the microsecond: "2026-11-12T14:31:25.798000Z". */
  const apiTime = (ms: number, micro = 0) => new Date(ms).toISOString().replace('Z', `${String(micro).padStart(3, '0')}Z`)
  /** The 100 rows read, `gap` ms apart from `start`, and the first one left out after them, as the API gives them. */
  const hundred = (start: number, gap: number) => ({
    read: Array.from({ length: 100 }, (_, i) => apiTime(start + i * gap)),
    leftOut: apiTime(start + 100 * gap),
  })
  const click = (quarter: number, rows: { read: string[]; leftOut: string | null }, chart = grid) =>
    laterStartLists({ unit: 'bucket', from: at(quarter), to: at(quarter + 1), grid: chart, ...rows })
  const drag = (from: number, to: number, rows: { read: string[]; leftOut: string | null }, chart = grid) =>
    laterStartLists({ unit: 'range', from, to, grid: chart, ...rows })

  it('on a clicked bucket: the first row left out is in the next bucket or after, and a row read is before it', () => {
    // 14:30 to 14:45, 10 s apart from 14:30:05: the 100th at 14:46:35, the first left out at 14:46:45
    expect(click(1, hundred(at(1) + 5 * S, 10 * S))).toBe(true)
    // At the next bucket's start exactly, the row is in it
    expect(click(1, { read: [apiTime(at(1) + 5 * S)], leftOut: apiTime(at(2)) })).toBe(true)
  })

  it('never on the chart’s last bucket, filling up or not: there is no next bucket', () => {
    // The bucket filling up, its list read again later than the chart: the first row left out after the bucket's end
    expect(click(7, { read: [apiTime(at(7) + 5 * S)], leftOut: apiTime(at(8) + 5 * 60 * S) })).toBe(false)
    // As read with the chart, before its now
    expect(click(7, hundred(at(7) + 5 * S, 0.5 * S))).toBe(false)
    // A chart that ended at 15:15: its last bucket, 15:00, closed, and the first row left out in the hour after it
    expect(click(3, { read: [apiTime(at(3) + 5 * S)], leftOut: apiTime(at(4) + 5 * 60 * S) }, { ...grid, to: at(4) })).toBe(false)
  })

  it('not when the first row left out is in the same second as the 100th, before the next bucket starts', () => {
    // As catalog's 124 rows in one second, here 14:31:25: the 100th at .799, the first left out at .800, before 14:45
    const second = at(1) + 85 * S
    const read = Array.from({ length: 100 }, (_, i) => apiTime(second + 700 + i))
    expect(click(1, { read, leftOut: apiTime(second + 800) })).toBe(false)
  })

  it('not when every row read is at the next bucket’s start or after: it would read the same 100 again', () => {
    // A quiet bucket, the 100 rows and more in the hour after it
    expect(click(1, hundred(at(2) + 5 * 60 * S, S))).toBe(false)
    // One at the next start exactly isn't before it; one a microsecond before it is, cut to the millisecond, not rounded
    expect(click(1, { read: [apiTime(at(2))], leftOut: apiTime(at(2) + S) })).toBe(false)
    expect(click(1, { read: [apiTime(at(2) - 1, 999)], leftOut: apiTime(at(2) + S) })).toBe(true)
    expect(click(1, { read: [], leftOut: apiTime(at(2) + S) })).toBe(false)
  })

  it('not when nothing was left out', () => {
    expect(click(1, { read: [apiTime(at(1) + 5 * S)], leftOut: null })).toBe(false)
  })

  it('after a drag: from the latest bucket on the chart after the drag’s start, at or before the first row left out', () => {
    // 14:15 to 15:00, 10 s apart from 14:15:05: the first left out at 14:31:45, so a range from 14:30 lists it,
    // though the drag itself ends later
    expect(drag(at(0), at(3), hundred(at(0) + 5 * S, 10 * S))).toBe(true)
    // 6 s apart, the first left out is at 14:25:05: no bucket after 14:15 starts by then
    expect(drag(at(0), at(3), hundred(at(0) + 5 * S, 6 * S))).toBe(false)
    // The drag starts at 14:30 itself: the latest start by 14:31:45 is the drag's own
    expect(drag(at(1), at(3), hundred(at(1) + 5 * S, S))).toBe(false)
    // Every row read from 14:30 on, the first left out at 14:31:45: a range from 14:30 reads the same 100 again
    expect(drag(at(0), at(3), hundred(at(1) + 5 * S, S))).toBe(false)
    // Into the bucket filling up, read again later: the first left out at 16:20, and the chart's last bucket starts at 16:00
    expect(drag(at(5), at(8), { read: [apiTime(at(5) + 5 * S)], leftOut: apiTime(at(8) + 5 * 60 * S) })).toBe(true)
    expect(drag(at(5), at(8), { read: [apiTime(at(7) + 5 * S)], leftOut: apiTime(at(8) + 5 * 60 * S) })).toBe(false)
  })
})

describe('picking whole buckets', () => {
  it('ends at the last bucket’s own end, even while it fills up', () => {
    expect(snapSelection(buckets, at(7), AS_OF)).toEqual({ from: at(7), to: at(8) })
    expect(snapSelection(buckets, at(1), at(4))).toEqual({ from: at(1), to: at(4) })
    expect(snapSelection(buckets, at(9), at(10))).toBeNull()
  })

  it('Earlier and Later move a bucket by one bucket', () => {
    expect(moveSelection(buckets, at(2), at(3), -1)).toEqual({ from: at(1), to: at(2) })
    expect(moveSelection(buckets, at(2), at(3), 1)).toEqual({ from: at(3), to: at(4) })
  })

  it('and a range by its own length', () => {
    expect(moveSelection(buckets, at(3), at(6), -1)).toEqual({ from: at(0), to: at(3) })
    expect(moveSelection(buckets, at(0), at(3), 1)).toEqual({ from: at(3), to: at(6) })
  })

  it('stop at the chart’s ends: no Earlier on the first bucket, no Later on the last', () => {
    expect(moveSelection(buckets, at(0), at(1), -1)).toBeNull()
    expect(moveSelection(buckets, at(7), at(8), 1)).toBeNull()
    // Short of a whole length from the end, a range goes as far as the chart does
    expect(moveSelection(buckets, at(3), at(6), 1)).toEqual({ from: at(5), to: at(8) })
    expect(moveSelection(buckets, at(9), at(10), -1)).toBeNull()
  })
})

describe('the link', () => {
  it('pins a range that ends now at the chart’s own now, and keeps the drill', () => {
    const params = writeDrill(new URLSearchParams('from=now-24h'), { chart: 'errors', from: at(0), to: at(3) })
    const link = new URL(drillLink('https://agenttel.example', '/slos/slo-1', params, { from: 'now-24h', to: 'now' }, new Date(AS_OF)))
    expect(link.origin + link.pathname).toBe('https://agenttel.example/slos/slo-1')
    expect(Date.parse(link.searchParams.get('from') as string)).toBe(Math.floor(AS_OF / 1000) * 1000 - 24 * 3_600_000)
    expect(Date.parse(link.searchParams.get('to') as string)).toBe(Math.floor(AS_OF / 1000) * 1000)
    // In UTC with Z, to the second, as every range in a link is written
    expect(link.searchParams.get('from')).toBe('2026-11-11T16:02:13Z')
    expect(link.searchParams.get('to')).toBe('2026-11-12T16:02:13Z')
    expect(readDrill(link.searchParams)).toEqual({ chart: 'errors', from: at(0), to: at(3) })
  })

  it('leaves a fixed range as it is', () => {
    const link = new URL(
      drillLink('https://agenttel.example', '/slos/slo-1', new URLSearchParams(), { from: '2026-11-11T16:00:00Z', to: '2026-11-12T16:00:00Z' }, new Date(AS_OF)),
    )
    expect(link.searchParams.get('from')).toBe('2026-11-11T16:00:00Z')
    expect(link.searchParams.get('to')).toBe('2026-11-12T16:00:00Z')
  })

  describe('Copy link', () => {
    /** A page on plain http, where clipboard.ts copies by execCommand: it copies or it doesn't, and what it had selected. */
    function copies(result: boolean) {
      const copied: string[] = []
      Object.defineProperty(window, 'isSecureContext', { configurable: true, value: false })
      const execCommand = vi.fn(() => {
        copied.push((document.activeElement as HTMLTextAreaElement).value)
        return result
      })
      Object.defineProperty(document, 'execCommand', { configurable: true, writable: true, value: execCommand })
      return copied
    }

    beforeEach(() => {
      toastDone.mockClear()
      toastFailed.mockClear()
    })
    afterEach(() => {
      delete (window as { isSecureContext?: boolean }).isSecureContext
      delete (document as { execCommand?: unknown }).execCommand
    })

    it('says "Link copied", once', async () => {
      const copied = copies(true)
      await expect(copyDrillLink('https://agenttel.example/slos/slo-1?drill=errors')).resolves.toBe(true)
      expect(copied).toEqual(['https://agenttel.example/slos/slo-1?drill=errors'])
      expect(toastDone).toHaveBeenCalledTimes(1)
      expect(toastDone).toHaveBeenCalledWith('Link copied')
      expect(toastFailed).not.toHaveBeenCalled()
    })

    it('says so when it could not copy, through the app’s own copy toast', async () => {
      copies(false)
      await expect(copyDrillLink('https://agenttel.example/')).resolves.toBe(false)
      expect(toastDone).not.toHaveBeenCalled()
      // clipboard.ts's words for a link, with no hint to select it: the pinned link isn't on screen
      expect(toastFailed).toHaveBeenCalledTimes(1)
      expect(toastFailed).toHaveBeenCalledWith("Couldn't copy the link", undefined)
    })
  })
})

describe('sameCount', () => {
  it('is less than half a request apart, or a billionth of the larger', () => {
    expect(sameCount(402, 402)).toBe(true)
    expect(sameCount(402, 402.4999)).toBe(true)
    expect(sameCount(402, 402.5)).toBe(true)
    expect(sameCount(402, 402.51)).toBe(false)
    expect(sameCount(0, 0.6)).toBe(false)
    expect(sameCount(4e12, 4e12 + 3000)).toBe(true)
    expect(sameCount(4e12, 4e12 + 5000)).toBe(false)
  })
})

describe('the pin a drill sends', () => {
  const chart = { from: '2026-11-12T14:15:00Z', to: '2026-11-12T16:02:13.418Z', step_seconds: 900, resolution_seconds: 60, as_of: '2026-11-12T16:02:13.418Z' }

  it('is the buckets with the chart’s own plan', () => {
    expect(chartPin(chart, at(1), at(4))).toEqual({
      from: '2026-11-12T14:30:00Z',
      to: '2026-11-12T15:15:00Z',
      step: 900,
      resolution: 60,
      as_of: '2026-11-12T16:02:13.418Z',
    })
  })

  it('starts where the chart counts from on its first bucket, which starts before that', () => {
    const inside = { ...chart, from: '2026-11-12T14:20:00+00:00' }
    expect(chartPin(inside, at(0), at(1))).toMatchObject({ from: '2026-11-12T14:20:00Z', to: '2026-11-12T14:30:00Z' })
    expect(chartPin(inside, at(0), at(4)).from).toBe('2026-11-12T14:20:00Z')
    // Any other bucket counts whole
    expect(chartPin(inside, at(1), at(4)).from).toBe('2026-11-12T14:30:00Z')
  })

  it('ends at the chart’s own end while the last bucket fills up, as the chart gave it', () => {
    expect(chartPin(chart, at(7), at(8)).to).toBe('2026-11-12T16:02:13.418Z')
  })

  it('adds up the picked bars, as the frozen chart drew them', () => {
    const series = [0, 1, 2, 3].map(i => ({ start: new Date(at(i)).toISOString(), total: 100 + i, errors: i, bad: i, sli: null, burn_rate: null, p99_ms: null }))
    expect(pickedBars(series, at(1), at(3))).toEqual({ total: 203, bad: 3 })
  })

  it('names one bucket a bucket, and more a range', () => {
    expect(selectionUnit(at(1), at(2), Q)).toBe('bucket')
    expect(selectionUnit(at(1), at(4), Q)).toBe('range')
  })
})

describe('apportion', () => {
  it('gives whole numbers that add up to the total, the largest remainders rounding up', () => {
    expect(apportion([133.4, 133.3, 133.3], 400)).toEqual([134, 133, 133])
    // Rounded on their own, 290.5 and 88.5 would make 403
    expect(apportion([290.5, 88.5, 23], 402)).toEqual([291, 88, 23])
    expect(apportion([289, 86, 23, 4], 402)).toEqual([289, 86, 23, 4])
  })

  it('rounds a fractional total, and scales rows that come to a little more or less', () => {
    expect(apportion([200.2, 201.7], 401.9)).toEqual([200, 202])
    expect(apportion([100, 100], 199)).toEqual([100, 99])
  })

  it('gives zeros without anything to share, and never a negative', () => {
    expect(apportion([0, 0], 5)).toEqual([0, 0])
    expect(apportion([], 5)).toEqual([])
    expect(apportion([-3, 6], 6)).toEqual([0, 6])
  })
})

describe('the panel’s times', () => {
  const local = (d: number, h: number, m = 0, s = 0) => new Date(2026, 10, d, h, m, s).getTime()

  it('reads a clock, with the date only when asked or on another day', () => {
    expect(clockText(local(12, 14, 38))).toBe('14:38')
    expect(clockText(local(12, 14, 44, 58), { seconds: true })).toBe('14:44:58')
    expect(clockText(local(12, 14, 38), { withDate: true })).toBe('12\u00a0Nov\u00a014:38')
    expect(clockText(local(11, 23, 50), { day: local(12, 0, 15) })).toBe('11\u00a0Nov\u00a023:50')
    expect(clockText(local(12, 0, 5), { day: local(12, 0, 15) })).toBe('00:05')
  })

  it('keeps a date with its time on one line, as every date and time in the panel is', () => {
    // A sentence breaks before or after "13 Nov 20:00", never inside it
    expect(NBSP).toBe('\u00a0')
    expect(clockText(local(13, 20), { withDate: true })).toBe('13\u00a0Nov\u00a020:00')
    expect(clockText(local(13, 20, 0, 5), { withDate: true, seconds: true })).toBe('13\u00a0Nov\u00a020:00:05')
    expect(dateText(local(2, 9))).toBe('2\u00a0Nov')
    expect(listStartText({ held_from: new Date(local(8, 1, 39)).toISOString(), kept_days: 7, reach_days: 7, cut_by: 'kept', expired: false, partly_expired: true })).toBe(
      '8\u00a0Nov\u00a001:39',
    )
  })

  it('says a list holds nothing because it has nothing to list: no row and no stored span', () => {
    const stored = (spans: number | null) => ({ spans, weight: spans, capped: false })
    expect(nothingToList({ spans: [], stored: stored(0) })).toBe(true)
    // Rows, or stored spans it hasn't listed, or spans it couldn't count in time: there's a list, or may be
    const row = { trace_id: 't', span_id: 's' } as unknown as Parameters<typeof nothingToList>[0]['spans'][number]
    expect(nothingToList({ spans: [row], stored: stored(1) })).toBe(false)
    expect(nothingToList({ spans: [], stored: stored(3) })).toBe(false)
    expect(nothingToList({ spans: [], stored: stored(null) })).toBe(false)
  })

  it('gives both ends of a span their dates only when it spans days', () => {
    expect(spanEnds(local(12, 14, 30), local(12, 15, 45))).toEqual(['14:30', '15:45'])
    expect(spanEnds(local(12, 23, 30), local(13, 0))).toEqual(['23:30', '00:00'])
    expect(spanEnds(local(12, 23, 30), local(13, 0, 45))).toEqual(['12\u00a0Nov\u00a023:30', '13\u00a0Nov\u00a000:45'])
  })

  // Both ends name their date when the span is 24 h or more by
  // the clock, or covers a whole local day; never "00:00" and "00:00", nor "10:00" and "10:00". Otherwise an end at
  // midnight keeps the short form. From the reader's own days, so the words hold in any zone; the day the
  // clocks go forward is 23 h in London and the day they go back 25 h, both 24 h elsewhere
  const d = (month: number, day: number, h = 0, m = 0) => new Date(2026, month, day, h, m).getTime()
  it('gives both ends of a span their dates when it is 24 h or more by the clock, or covers a whole local day, whatever its ends; otherwise the short form', () => {
    expect(spanEnds(local(12, 0), local(13, 0))).toEqual(['12\u00a0Nov\u00a000:00', '13\u00a0Nov\u00a000:00'])
    expect(spanEnds(d(9, 25), d(9, 26))).toEqual(['25\u00a0Oct\u00a000:00', '26\u00a0Oct\u00a000:00'])
    expect(spanEnds(local(12, 14, 30), local(13, 14, 30))).toEqual(['12\u00a0Nov\u00a014:30', '13\u00a0Nov\u00a014:30'])
    expect(spanEnds(local(12, 10), local(13, 10))).toEqual(['12\u00a0Nov\u00a010:00', '13\u00a0Nov\u00a010:00'])
    // Neither 24 h by the clock nor a whole local day: the short form, an end at midnight undated
    expect(spanEnds(local(12, 1), local(13, 0))).toEqual(['01:00', '00:00'])
    expect(spanEnds(local(12, 22), local(13, 0))).toEqual(['22:00', '00:00'])
    expect(spanEnds(local(12, 23, 45), local(13, 0))).toEqual(['23:45', '00:00'])
  })

  // A 23 h day the clocks go forward is a whole local day: without its dates it would read "00:00" and
  // "00:00" again. In Europe (London the gates' zone) it's 29 Mar 2026; elsewhere the same span is a whole day of 24 h
  it('gives both ends their dates on the day the clocks go forward, 23 h in Europe: under 24 h by the clock, but a whole local day', () => {
    expect(spanEnds(d(2, 29), d(2, 30))).toEqual(['29\u00a0Mar\u00a000:00', '30\u00a0Mar\u00a000:00'])
    expect(spanEnds(d(2, 29, 12), d(2, 30, 12))).toEqual(['29\u00a0Mar\u00a012:00', '30\u00a0Mar\u00a012:00'])
  })

  // 24 h by the clock is dated, whole local day or not. The day the clocks go back is 25 h in Europe
  // (London the gates' zone: 25 Oct 2026), so 24 h from 00:30 there ends at 23:30 the same day, under a whole local day:
  // dated all the same, or it would read "00:30 to 23:30". Elsewhere the same 24 h ends at 00:30 the next day, a whole
  // local day too
  it('gives both ends their dates for a span of 24 h by the clock on the day the clocks go back, 25 h in Europe: under a whole local day there, dated all the same', () => {
    const from = d(9, 25, 0, 30)
    const to = from + 24 * 3_600_000
    const sameDay = new Date(to).getDate() === 25
    expect(spanEnds(from, to)).toEqual(['25\u00a0Oct\u00a000:30', sameDay ? '25\u00a0Oct\u00a023:30' : '26\u00a0Oct\u00a000:30'])
    // An hour less is under 24 h by the clock and under a whole local day in every zone: the short form
    expect(spanEnds(from, to - 3_600_000)).toEqual(['00:30', sameDay ? '22:30' : '23:30'])
  })

  it('names whole local days by their first and last day, what they share once, as By time and the header name them', () => {
    // Its last day is the one before its end at midnight: 6 Nov 00:00 to 8 Nov 00:00 is 6 and 7 Nov, never "6 Nov – 8 Nov"
    expect(wholeDays(local(6, 0), local(8, 0))).toBe('6 – 7\u00a0Nov')
    expect(wholeDays(new Date(2026, 9, 31).getTime(), local(2, 0))).toBe('31\u00a0Oct – 1\u00a0Nov')
    expect(wholeDays(local(1, 0), local(15, 0))).toBe('1 – 14\u00a0Nov')
    // One day, or a shorter last bar on one day, is that day
    expect(wholeDays(local(7, 0), local(8, 0))).toBe('7\u00a0Nov')
    expect(wholeDays(local(10, 0), local(11, 0))).toBe('10\u00a0Nov')
    // In the tooltip's spacing
    expect(wholeDays(local(7, 0), local(8, 0), 'D MMM')).toBe('7 Nov')
    // Not whole local days, so none: a bar from UTC's midnight where it's 05:30, one ending at noon, and one from a
    // drag's start at noon, each named by its start
    expect(wholeDays(local(6, 5, 30), local(8, 5, 30))).toBeNull()
    expect(wholeDays(local(6, 0), local(8, 12))).toBeNull()
    expect(wholeDays(local(3, 12), local(5, 12))).toBeNull()
  })
})

describe('Open in Traces', () => {
  const errors = {
    service: 'checkout',
    operation: 'POST /payments',
    entry: 'served',
    tab: 'errors',
    min_duration: null,
    from: '2026-11-12T14:30:00Z',
    to: '2026-11-12T14:45:00Z',
  } as const

  it('lands on the errors tab for the list’s operation and range, in the order the Traces page writes its URL', () => {
    expect(tracesHref(errors)).toBe(
      '/traces?from=2026-11-12T14%3A30%3A00Z&to=2026-11-12T14%3A45%3A00Z&tab=errors&service=checkout&operation=POST+%2Fpayments&entry=served',
    )
  })

  it('and on the slow tab at the SLO’s own threshold, as the link gives it', () => {
    const href = new URL(
      tracesHref({ service: 'search', operation: null, entry: null, tab: 'slow', min_duration: 300, from: 'a', to: 'b' }),
      'http://x',
    )
    expect(Object.fromEntries(href.searchParams)).toEqual({ service: 'search', tab: 'slow', min_duration: '300', from: 'a', to: 'b' })
  })

  it('and on the all tab for a list of every request, which names no operation', () => {
    const href = new URL(tracesHref({ ...errors, operation: null, entry: null, tab: 'all' }), 'http://x')
    expect(Object.fromEntries(href.searchParams)).toEqual({ service: 'checkout', from: errors.from, to: errors.to })
  })

  it('takes the range where the list reads as the server gives it, never rebuilt', () => {
    const at = (link: { from: string; to: string }) => {
      const href = new URL(tracesHref({ ...errors, ...link }), 'http://x')
      return [href.searchParams.get('from'), href.searchParams.get('to')]
    }
    // A bucket still filling up: the list stops at the chart's as_of, to the millisecond
    expect(at({ from: '2026-11-12T16:00:00Z', to: '2026-11-12T16:02:13.418Z' })).toEqual(['2026-11-12T16:00:00Z', '2026-11-12T16:02:13.418Z'])
    // A 9-day drag: the list starts at the traces still held, 7 days before its end at most
    expect(at({ from: '2026-11-05T16:08:00Z', to: '2026-11-12T12:00:00Z' })).toEqual(['2026-11-05T16:08:00Z', '2026-11-12T12:00:00Z'])
  })

  it('keeps a link that ends after the browser’s clock inside the minute the Traces page allows, and cuts one past it', () => {
    vi.useFakeTimers({ now: Date.parse('2026-11-12T16:01:40.250Z'), toFake: ['Date'] })
    try {
      const at = (to: string) => {
        const href = new URL(tracesHref({ ...errors, from: '2026-11-12T16:00:00Z', to }), 'http://x')
        return [href.searchParams.get('from'), href.searchParams.get('to')]
      }
      // The server's as_of a little ahead of this clock: kept to the millisecond, up to the page's minute exactly
      expect(at('2026-11-12T16:02:13.418Z')).toEqual(['2026-11-12T16:00:00Z', '2026-11-12T16:02:13.418Z'])
      expect(at('2026-11-12T16:02:40.250Z')).toEqual(['2026-11-12T16:00:00Z', '2026-11-12T16:02:40.250Z'])
      // A browser behind the server by more: the page would say the range ends in the future, so it ends at now, to the second
      expect(at('2026-11-12T16:02:40.251Z')).toEqual(['2026-11-12T16:00:00Z', '2026-11-12T16:01:40Z'])
      expect(at('2026-11-12T16:05:00Z')).toEqual(['2026-11-12T16:00:00Z', '2026-11-12T16:01:40Z'])
    } finally {
      vi.useRealTimers()
    }
  })

  describe('before the list is in: the link the server gives its list, from the breakdown', () => {
    // The links the backend's own tests give, as its API serializes them (tests/test_slo_bad_requests.py, and
    // tests/test_drill_plan.py's held_traces, raw_window and raw_end, which link_from and link_to are): checkout's
    // POST /payments availability SLO, which counts what it served, and a 300 ms latency SLO, against a chart read
    // at 16:02:13.418, on an install keeping traces 7 days, so held from 5 Nov 16:08
    const AS_OF = '2026-11-12T16:02:13.418000Z'
    const HELD = { held_from: '2026-11-05T16:08:00Z' }
    const payments = { service_name: 'checkout', operation_name: 'POST /payments', slo_type: 'availability', threshold_ms: null } as const
    const pin = (from: string, to: string, step = 900, resolution = 60) => ({ from, to, step, resolution, as_of: AS_OF })
    const same = (built: Parameters<typeof tracesHref>[0], served: Parameters<typeof tracesHref>[0]) => {
      expect(built).toEqual(served)
      expect(tracesHref(built)).toBe(tracesHref(served))
    }
    const days = (link: { from: string; to: string }) => (Date.parse(link.to) - Date.parse(link.from)) / 86_400_000

    it('a closed bucket inside the traces held: its own start and end (test_every_request_the_bar_counts_is_listed_newest_first_and_by_status)', () => {
      same(listTracesLink(payments, pin('2026-11-12T14:30:00Z', '2026-11-12T14:45:00Z'), HELD, 'served'), {
        service: 'checkout', operation: 'POST /payments', entry: 'served', tab: 'errors', min_duration: null,
        from: '2026-11-12T14:30:00Z', to: '2026-11-12T14:45:00Z',
      })
    })

    it('starts where the list reads when the traces held start later: never more than the 7 days one list reaches back (test_a_list_says_which_limit_starts_it_late, test_open_in_traces_over_a_drag_past_7_days_opens_the_days_the_list_reads)', () => {
      // A 10-day drag of the 30-day chart: the traces kept start the list, or on an install keeping 30 days, the reach
      const tenDays = pin('2026-11-02T12:00:00Z', '2026-11-12T12:00:00Z', 21_600, 3600)
      const kept = listTracesLink(payments, tenDays, HELD, 'served')
      const reach = listTracesLink(payments, tenDays, { held_from: '2026-11-05T12:00:00Z' }, 'served')
      expect([kept.from, kept.to]).toEqual(['2026-11-05T16:08:00Z', '2026-11-12T12:00:00Z'])
      expect([reach.from, reach.to]).toEqual(['2026-11-05T12:00:00Z', '2026-11-12T12:00:00Z'])
      expect([days(kept) < 7, days(reach)]).toEqual([true, 7])
      // Eight days up to the bucket still filling up, its rollups kept longer than its traces (test_a_raw_read_never_covers_more_than_a_lookup)
      const live = listTracesLink(payments, pin('2026-11-04T12:00:00Z', AS_OF, 21_600, 3600), HELD, 'served')
      expect([live.from, live.to]).toEqual(['2026-11-05T16:08:00Z', AS_OF])
    })

    it('and where an hourly bar the horizon cuts through began counting, which no limit cut (test_a_list_never_starts_before_its_hourly_bar_does, test_open_in_traces_on_an_hourly_bar_the_horizon_cuts_through_opens_what_the_bar_counted)', () => {
      const link = listTracesLink(payments, pin('2026-11-05T12:00:00Z', '2026-11-05T18:00:00Z', 21_600, 3600), { held_from: '2026-11-05T17:00:00Z' }, 'served')
      expect([link.from, link.to]).toEqual(['2026-11-05T17:00:00Z', '2026-11-05T18:00:00Z'])
    })

    it('ends at the end of to’s minute or hour, or at the chart’s as_of as the chart gave it, whichever is first (test_open_in_traces_ends_where_the_list_stops_reading)', () => {
      const to = (from: string, end: string, step?: number, resolution?: number) => listTracesLink(payments, pin(from, end, step, resolution), HELD, 'served').to
      // A past range's to inside its minute
      expect(to('2026-11-12T14:30:00Z', '2026-11-12T14:44:30Z')).toBe('2026-11-12T14:45:00Z')
      // A to a little after as_of, from a clock a little off, and a bucket still filling up's to, the chart's own
      expect(to('2026-11-12T16:00:00Z', '2026-11-12T16:02:43.418000Z')).toBe(AS_OF)
      expect(to('2026-11-12T16:00:00Z', AS_OF)).toBe(AS_OF)
      // An hourly chart's bucket still filling up ends at as_of, not the end of its hour
      expect(to('2026-11-12T12:00:00Z', AS_OF, 21_600, 3600)).toBe(AS_OF)
      expect(to('2026-11-12T12:00:00Z', '2026-11-12T14:20:00Z', 21_600, 3600)).toBe('2026-11-12T15:00:00Z')
    })

    it('a latency SLO’s slow tab at its own threshold (test_a_latency_slos_slow_requests_come_slowest_first); a whole service names no operation, and one counting every span no entry', () => {
      const search = { service_name: 'checkout', operation_name: 'POST /payments', slo_type: 'latency', threshold_ms: 300 } as const
      same(listTracesLink(search, pin('2026-11-12T14:30:00Z', '2026-11-12T14:45:00Z'), HELD, 'served'), {
        service: 'checkout', operation: 'POST /payments', entry: 'served', tab: 'slow', min_duration: 300,
        from: '2026-11-12T14:30:00Z', to: '2026-11-12T14:45:00Z',
      })
      const every = listTracesLink({ ...payments, operation_name: null }, pin('2026-11-12T14:30:00Z', '2026-11-12T14:45:00Z'), HELD, 'all')
      expect([every.operation, every.entry]).toEqual([null, null])
    })
  })
})

describe('the panel’s words', () => {
  it('heads By time by its bar, for exactly the widths the API gives, each kept whole: By with what follows, a number with its unit', () => {
    expect([60, 300, 900, 3600, 21_600, 86_400, 172_800, 432_000, 7_776_000].map(byTimeHeading)).toEqual([
      'By\u00a0minute',
      'By\u00a05\u00a0minutes',
      'By\u00a015\u00a0minutes',
      'By\u00a0hour',
      'By\u00a06\u00a0hours',
      'By\u00a0day',
      'By\u00a02\u00a0days',
      'By\u00a05\u00a0days',
      'By\u00a090\u00a0days',
    ])
  })

  it('has no heading for any other width, rather than words nobody approved', () => {
    // 172,801 and 216,000 are 2 days or more, but not whole days
    for (const s of [120, 1800, 7200, 43_200, 90_000, 129_600, 172_801, 216_000, 0, -60, 30, 86_400.5, Number.NaN]) {
      expect(byTimeHeading(s), String(s)).toBeNull()
    }
  })

  it('gives the limits the API finds in the approved words, character for character', () => {
    const errors = badWords(false, '300 ms').noun
    const slow = badWords(true, '300 ms').noun
    // Sampled
    expect(onlySomeKept('402')).toBe('Only some traces are kept here, so the list holds fewer than 402. The counts above are complete.')
    // Part expired, and its By status row
    expect(tracesPartlyExpired('7 days', '5 Nov 16:08', 'range')).toBe(
      'Traces are kept for 7 days, so this list starts at 5 Nov 16:08. The counts above cover the whole range.',
    )
    // On one bucket, the noun swapped for it
    expect(tracesPartlyExpired('7 days', '5 Nov 16:08', 'bucket')).toBe(
      'Traces are kept for 7 days, so this list starts at 5 Nov 16:08. The counts above cover the whole bucket.',
    )
    expect(TRACES_EXPIRED_ROW).toBe('Traces expired')
    // No trace kept, and its By status row; "errors" is "slow requests" on a latency SLO
    expect(noKeptTrace(4, '4', errors)).toBe("4 of these errors have no kept trace, so they can't be listed.")
    expect(noKeptTrace(12, '12', slow)).toBe("12 of these slow requests have no kept trace, so they can't be listed.")
    expect(NO_TRACE_KEPT_ROW).toBe('No trace kept')
    // Too many
    expect(tooManyToSort(errors)).toBe('Too many errors to sort by status for this range. Pick a shorter one.')
    expect(tooManyToList(errors)).toBe('Too many errors to list for this range. Pick a shorter one.')
    expect(tooManyToList(slow)).toBe('Too many slow requests to list for this range. Pick a shorter one.')
    // At 100
    expect(listStops(100)).toBe('The list stops at 100. A shorter range shows others.')
    // On one bucket: the page zoomed to it, or the first sentence alone where that gives none shorter
    expect(tooManyToSortBucket(errors, true)).toBe('Too many errors to sort by status for this bucket. Zoom the page to it for shorter buckets.')
    expect(tooManyToSortBucket(slow, false)).toBe('Too many slow requests to sort by status for this bucket.')
    expect(tooManyToListBucket(errors, true)).toBe('Too many errors to list for this bucket. Zoom the page to it for shorter buckets.')
    expect(tooManyToListBucket(slow, true)).toBe('Too many slow requests to list for this bucket. Zoom the page to it for shorter buckets.')
    expect(tooManyToListBucket(errors, false)).toBe('Too many errors to list for this bucket.')
    expect(listStopsBucket(100, true)).toBe('The list stops at 100. Zoom the page to this bucket for shorter ones.')
    expect(listStopsBucket(100, false)).toBe('The list stops at 100.')
    // The agents' list, oldest first from its span's start: only a later start shows what came after, where one lists it
    expect(activityStops(100, 'bucket', true)).toBe('The list stops at 100. The next bucket shows what came after.')
    expect(activityStops(100, 'range', true)).toBe('The list stops at 100. A range that starts later shows what came after.')
    expect(activityStops(100, 'bucket', false)).toBe('The list stops at 100.')
    expect(activityStops(100, 'range', false)).toBe('The list stops at 100.')
    // Earlier alert, its long window as a length
    expect(raisedBefore('bucket', lengthWords(3_600_000) as string)).toBe("Raised before this bucket. It isn't raised again within 1\u00a0h.")
    // Old activity
    expect(olderActivityFrom('2 Jul 09:00')).toBe("Older activity isn't kept, so this starts at 2 Jul 09:00.")
    expect(olderActivityNone('range')).toBe("Older activity isn't kept, so there's none for this range.")
    // Nothing recorded: on an SLO's chart for this SLO, whose rows the list holds; on a service's, for the service,
    // either ending at a time or "now"
    expect(nothingRecorded(THIS_SLO, '09:00', '11:00')).toBe('Nothing recorded for this SLO from 09:00 to 11:00.')
    expect(nothingRecorded('checkout', '09:00', '11:00')).toBe('Nothing recorded for checkout from 09:00 to 11:00.')
    expect(nothingRecordedToNow(THIS_SLO, '16:28')).toBe('Nothing recorded for this SLO from 16:28 to now.')
    expect(nothingRecordedToNow('checkout', '16:28')).toBe('Nothing recorded for checkout from 16:28 to now.')
    // By time: the busiest bar of a day by its date, of more by its days, a shorter one by its time, dated over days
    expect(mostOn('2 Nov', '1,146 errors')).toBe('most on 2 Nov: 1,146 errors')
    expect(mostOn('6 – 7\u00a0Nov', '2,213 errors')).toBe('most on 6 – 7\u00a0Nov: 2,213 errors')
    expect(mostAt('12 Nov 14:30', '214 errors')).toBe('most at 12 Nov 14:30: 214 errors')
    // Labels
    expect(otherOperations(12)).toBe('12 other operations')
    expect(statusLabel('grpc', 14)).toBe('gRPC 14 Unavailable')
    expect(NO_STATUS_CODE).toBe('No status code')
    // A long range by its first and last day, and its length in days: to 12 Nov 00:00, its last day is 11 Nov
    const aug14 = new Date(2026, 7, 14).getTime()
    expect(`${wholeDays(aug14, new Date(2026, 10, 12).getTime())} · ${lengthWords(90 * 86_400_000)}`).toBe('14\u00a0Aug – 11\u00a0Nov · 90\u00a0days')
    expect(lengthWords(9 * 86_400_000)).toBe('9\u00a0days')
  })

  it('gives one of each in the approved singular', () => {
    expect(badWords(false, '300 ms').count(1)).toBe('1 error')
    // A breakdown of one: that one alone, never "All 1 error"
    expect(allOf(1, badWords(false, '300 ms').count(1))).toBe('1 error')
    expect(allOf(1, badWords(true, '300\u00a0ms').count(1))).toBe('1 over 300\u00a0ms')
    // Sampled weights round as the count prints them
    expect(allOf(0.6, badWords(false, '300 ms').count(0.6))).toBe('1 error')
    expect(allOf(402, badWords(false, '300 ms').count(402))).toBe('All 402 errors')
    expect(allOf(2, badWords(true, '300\u00a0ms').count(2))).toBe('All 2 over 300\u00a0ms')
    expect(ofRequests(1, false)).toBe('of 1 request')
    expect(otherOperations(1)).toBe('1 other operation')
    expect(keptFor(1)).toBe('1\u00a0day')
    expect(tracesPartlyExpired(keptFor(1), '12\u00a0Nov\u00a014:38', 'bucket')).toBe(
      'Traces are kept for 1\u00a0day, so this list starts at 12\u00a0Nov\u00a014:38. The counts above cover the whole bucket.',
    )
    expect(tracesExpired(keptFor(1), 'errors')).toBe("Traces are kept for 1\u00a0day, so these errors can't be listed. The counts above still hold.")
    expect(keptFor(7)).toBe('7\u00a0days')
    // One request with no kept trace, on an availability SLO and on a latency one
    expect(noKeptTrace(1, '1', badWords(false, '300 ms').noun)).toBe("1 of these errors has no kept trace, so it can't be listed.")
    expect(noKeptTrace(1, '1', badWords(true, '300 ms').noun)).toBe("1 of these slow requests has no kept trace, so it can't be listed.")
  })

  it('says why a list starts late: the traces kept in the approved line, the list’s reach in its placeholder', () => {
    expect(listReach(7, '5\u00a0Nov\u00a016:08')).toBe(
      'A list covers at most the last 7\u00a0days of a range, so this one starts at 5\u00a0Nov\u00a016:08. The counts above cover the whole range.',
    )
    // Its days in keptFor's words: "1 day", never "1 days"
    expect(listReach(1, '11\u00a0Nov\u00a016:08')).toBe(
      'A list covers at most the last 1\u00a0day of a range, so this one starts at 11\u00a0Nov\u00a016:08. The counts above cover the whole range.',
    )
    expect(notListedRow('5 Nov 16:08')).toBe('Before 5 Nov 16:08')
    const traces = { held_from: '2026-11-05T12:00:00Z', expired: false, partly_expired: true, reach_days: 7 }
    // As the server says
    expect(listCut({ ...traces, kept_days: 7, cut_by: 'kept' })).toEqual({ by: 'kept', days: 7 })
    expect(listCut({ ...traces, kept_days: 30, cut_by: 'reach' })).toEqual({ by: 'reach', days: 7 })
    expect(listCut({ ...traces, kept_days: null, cut_by: 'reach' })).toEqual({ by: 'reach', days: 7 })
    // Nothing deleted: only the reach can cut a list, whatever else is said
    expect(listCut({ ...traces, kept_days: null, cut_by: 'kept' })).toEqual({ by: 'reach', days: 7 })
    expect(listCut({ ...traces, kept_days: null, cut_by: null })).toEqual({ by: 'reach', days: 7 })
    // A list nothing cut short still says its kept days, for an expired selection's line
    expect(listCut({ ...traces, kept_days: 3, cut_by: null })).toEqual({ by: 'kept', days: 3 })
  })

  it('keeps a number with its unit, and a range’s dates each whole, its en dash free to break', () => {
    expect(lengthWords(4 * 3_600_000)).toBe('4\u00a0h')
    expect(lengthWords(30 * 3_600_000)).toBe('30\u00a0h')
    // "1 h 30 min" is one length, kept whole as a date is with its time
    expect(lengthWords(90 * 60_000)).toBe('1\u00a0h\u00a030\u00a0min')
    expect(keptFor(7)).toBe('7\u00a0days')
    expect(deployedWhere('checkout', 18, 'bucket')).toBe(' to checkout · 18\u00a0min before this bucket')
    expect(deployedWhere('checkout', null, 'range')).toBe(' to checkout · in this range')
    // The spaces around the en dash are plain ones
    expect(wholeDays(new Date(2026, 7, 14).getTime(), new Date(2026, 10, 12).getTime())).toBe('14\u00a0Aug – 11\u00a0Nov')
  })

  it('keeps a threshold or a duration from main’s formatters with its unit in the panel’s words, the formatters as they are', () => {
    expect(withUnit(formatMs(1200))).toBe('1.2\u00a0s')
    // A slow row from 10 s, with its decimal
    expect(withUnit(formatMs(10_683))).toBe('10.7\u00a0s')
    expect(withUnit(formatMs(806.9))).toBe('807\u00a0ms')
    expect(withUnit(formatMs(0.004))).toBe('<0.01\u00a0ms')
    expect(withUnit(thresholdText({ threshold_ms: 800 }))).toBe('800\u00a0ms')
    expect(withUnit(thresholdText({ threshold_ms: 1.27 }))).toBe('1.27\u00a0ms')
    // Words with no number, and the dash for no value, are left as they are
    expect(withUnit(thresholdText({ threshold_ms: null }))).toBe('the threshold')
    expect(withUnit(formatMs(null))).toBe('—')
    // The shared formatters, for the other pages, are unchanged
    expect([formatMs(1200), thresholdText({ threshold_ms: 800 })]).toEqual(['1.2 s', '800 ms'])
    // As the panel's sentences, cells and bands put them: only a number and its unit are held together
    const slow = badWords(true, withUnit(thresholdText({ threshold_ms: 800 })))
    expect([slow.cell, slow.count(12), slow.none('bucket')]).toEqual(['Over 800\u00a0ms', '12 over 800\u00a0ms', 'No requests over 800\u00a0ms in this bucket.'])
    expect(underCell(withUnit(thresholdText({ threshold_ms: 800 })))).toBe('Under 800\u00a0ms')
    expect(bandBetween(withUnit(formatMs(300)), withUnit(formatMs(1000)))).toBe('300\u00a0ms to 1\u00a0s')
  })

  it('says how long traces are kept in its own words, never as a length', () => {
    const D = 86_400_000
    expect(keptFor(1)).toBe('1\u00a0day')
    expect(lengthWords(D)).toBe('24\u00a0h')
    expect(keptFor(2)).toBe('2\u00a0days')
    expect(keptFor(7)).toBe('7\u00a0days')
    expect(keptFor(30)).toBe('30\u00a0days')
  })

  it('ends What changed’s empty line at now while the last bucket is still filling up', () => {
    expect(noDeploysToNow('15:00')).toBe('No deploys from 15:00 to now.')
    expect(noDeploys('13:30', '14:45')).toBe('No deploys from 13:30 to 14:45.')
  })

  it('measures a length in one set of words, nothing rounded, at each edge of its rules', () => {
    const MIN = 60_000
    const H = 60 * MIN
    const D = 24 * H
    // Minutes under an hour
    expect(lengthWords(MIN)).toBe('1\u00a0min')
    expect(lengthWords(45 * MIN)).toBe('45\u00a0min')
    expect(lengthWords(59 * MIN)).toBe('59\u00a0min')
    // Whole hours, at any length that isn't whole days from 2 days
    expect(lengthWords(60 * MIN)).toBe('1\u00a0h')
    expect(lengthWords(2 * H)).toBe('2\u00a0h')
    expect(lengthWords(24 * H)).toBe('24\u00a0h')
    expect(lengthWords(47 * H)).toBe('47\u00a0h')
    expect(lengthWords(49 * H)).toBe('49\u00a0h')
    expect(lengthWords(73 * H)).toBe('73\u00a0h')
    // Hours and minutes otherwise
    expect(lengthWords(61 * MIN)).toBe('1\u00a0h\u00a01\u00a0min')
    expect(lengthWords(90 * MIN)).toBe('1\u00a0h\u00a030\u00a0min')
    expect(lengthWords(23 * H + 59 * MIN)).toBe('23\u00a0h\u00a059\u00a0min')
    expect(lengthWords(30 * H + 15 * MIN)).toBe('30\u00a0h\u00a015\u00a0min')
    expect(lengthWords(47 * H + 45 * MIN)).toBe('47\u00a0h\u00a045\u00a0min')
    expect(lengthWords(48 * H + 15 * MIN)).toBe('48\u00a0h\u00a015\u00a0min')
    // Whole days from 2 days
    expect(lengthWords(48 * H)).toBe('2\u00a0days')
    expect(lengthWords(72 * H)).toBe('3\u00a0days')
    expect(lengthWords(90 * D)).toBe('90\u00a0days')
    // Nothing under a minute, or off a whole minute
    expect(lengthWords(0)).toBeNull()
    expect(lengthWords(30_000)).toBeNull()
    expect(lengthWords(MIN - 1)).toBeNull()
    expect(lengthWords(90_000)).toBeNull()
    expect(lengthWords(Number.NaN)).toBeNull()
    expect(lengthWords(Number.POSITIVE_INFINITY)).toBeNull()
  })

  it('words an earlier alert’s window by each long window the alert table has', () => {
    // BURN_RATE_ALERT_WINDOWS' long windows: 1 h, 6 h, 24 h and 72 h
    expect([1, 6, 24, 72].map(h => raisedBefore('range', lengthWords(h * 3_600_000) as string))).toEqual([
      "Raised before this range. It isn't raised again within 1\u00a0h.",
      "Raised before this range. It isn't raised again within 6\u00a0h.",
      "Raised before this range. It isn't raised again within 24\u00a0h.",
      "Raised before this range. It isn't raised again within 3\u00a0days.",
    ])
  })

  it('bands a latency SLO’s slow requests by the round edges the API gives, 1-3-10', () => {
    const band = (from: number, to: number | null) => (to == null ? bandOver(formatMs(from)) : bandBetween(formatMs(from), formatMs(to)))
    expect([band(300, 1000), band(1000, 3000), band(3000, null)]).toEqual(['300 ms to 1 s', '1 s to 3 s', 'Over 3 s'])
    expect([band(250, 1000), band(1000, 3000), band(3000, null)]).toEqual(['250 ms to 1 s', '1 s to 3 s', 'Over 3 s'])
    expect([band(1000, 3000), band(3000, 10_000), band(10_000, null)]).toEqual(['1 s to 3 s', '3 s to 10 s', 'Over 10 s'])
  })

  it('labels a status by its reason phrase, gRPC by its name, and none as none', () => {
    expect(statusLabel('http', 502)).toBe('502 Bad Gateway')
    expect(statusLabel('http', 504)).toBe('504 Gateway Timeout')
    expect(statusLabel('http', 500)).toBe('500 Internal Server Error')
    expect(statusLabel('grpc', 14)).toBe('gRPC 14 Unavailable')
    expect(statusLabel('grpc', 4)).toBe('gRPC 4 Deadline exceeded')
    expect(statusLabel(null, null)).toBe('No status code')
  })

  it('gives a code with no name its number alone', () => {
    expect(statusLabel('http', 418)).toBe('418')
    expect(statusLabel('http', 599)).toBe('599')
    expect(statusLabel('grpc', 17)).toBe('gRPC 17')
  })

  it('gives a request row the code By status counts it under, by its number alone: gRPC with its scheme', () => {
    expect(rowStatus('http', 502)).toBe('502')
    expect(rowStatus('grpc', 14)).toBe('gRPC 14')
    expect(rowStatus(null, null)).toBeNull()
  })

  it('calls a status OK exactly where By status’s label does, 200 and gRPC 0, and none with no status code', () => {
    expect(statusOk('http', 200)).toBe(true)
    expect(statusOk('grpc', 0)).toBe(true)
    expect(statusOk('grpc', 13)).toBe(false)
    expect(statusOk('http', 500)).toBe(false)
    expect(statusOk(null, null)).toBe(false)
    // Every code, read from the same names: a row is never grey for a status By status names otherwise, nor red for one it calls OK
    const codes = [
      ...Array.from({ length: 500 }, (_, i) => ['http', 100 + i] as const),
      ...Array.from({ length: 18 }, (_, i) => ['grpc', i] as const),
    ]
    for (const [scheme, code] of codes) expect(statusOk(scheme, code), `${scheme} ${code}`).toBe(statusLabel(scheme, code).endsWith(' OK'))
  })

  it('counts requests in full, one as one', () => {
    expect(ofRequests(1812, false)).toBe('of 1,812 requests')
    // "so far" kept together, so it moves to the next line whole; the space before it breaks
    expect(ofRequests(806, true)).toBe('of 806 requests so\u00a0far')
    expect(ofRequests(539, true).split(' ')).toEqual(['of', '539', 'requests', 'so\u00a0far'])
    expect(SO_FAR).toBe('so\u00a0far')
    expect(ofRequests(1, false)).toBe('of 1 request')
  })

  it('names what an SLO counts in the chart’s words', () => {
    const errors = badWords(false, '300 ms')
    expect([errors.cell, errors.count(30), errors.count(1), errors.count(1812.4), errors.list, errors.none('range')]).toEqual([
      'Errors',
      '30 errors',
      '1 error',
      '1,812 errors',
      'The errors',
      'No errors in this range.',
    ])
    const slow = badWords(true, '300 ms')
    expect([slow.cell, slow.count(12), slow.list, slow.none('bucket')]).toEqual([
      'Over 300 ms',
      '12 over 300 ms',
      'The slow requests',
      'No requests over 300 ms in this bucket.',
    ])
  })
})
