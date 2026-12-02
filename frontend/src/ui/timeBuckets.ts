/**
 * A time chart's buckets, for picking one or a range: where each starts and ends, which one holds a time
 * on the axis and which one's point is nearest it, and how a bucket or a range reads.
 */
import dayjs from 'dayjs'
import { DATE_FORMAT, afterEnds, datedFormat, daySpan, lengthWords } from '@/lib/drillWords'
import type { TimeChartData, TimeInput } from './TimeChart'

const MINUTE = 60_000
const DAY = 86_400_000

/** The chart's words for a bucket with nothing in it, and for one that hasn't finished. */
export const NO_DATA = 'No data'
export const IN_PROGRESS = 'in progress'

export function toMs(t: TimeInput): number {
  return t instanceof Date ? t.getTime() : typeof t === 'number' ? t : Date.parse(t)
}

const clock = (bucketMs: number) => (bucketMs < MINUTE ? 'HH:mm:ss' : 'HH:mm')

/**
 * A bucket as the tooltip gives it: "12 Nov 14:30 – 14:45", or a whole local day's: "12 Nov" (wholeDays). Otherwise by
 * its times, as every span is (clockSpan): one running past local midnight with its end's date, "12 Nov 23:30 – 13 Nov
 * 00:30", one ending at it in the short form, "12 Nov 23:45 – 00:00", and one of a day or more that isn't whole local
 * days, as the series' days are UTC's, "6 Nov 05:30 – 7 Nov 05:30". `together` keeps day, month and time on one line,
 * as the drill's words do (datedFormat); the tooltip's are spaced as they always were.
 */
export function formatBucket(t: number, bucketMs: number, { together = false }: { together?: boolean } = {}): string {
  const fmt = clock(bucketMs)
  const dated = together ? datedFormat(fmt) : `D MMM ${fmt}`
  return wholeDays(t, t + bucketMs, together ? DATE_FORMAT : 'D MMM') ?? clockSpan(t, t + bucketMs, fmt, { dated })
}

/** One bucket a reader can pick. */
export interface ChartBucket {
  /** What a pick reports, [from, to): the last bucket's end is cut at the chart's end. */
  from: number
  to: number
  /** Where its point is on the line, and so where the tooltip finds it: the bucket's start, or a reading's time. */
  at: number
  /** Its own end, which its words give: "15:45 – 16:00 · in progress" while `to` is now. */
  end: number
}

/** More buckets than this is a step too small for the range: nothing to pick. */
const MAX_BUCKETS = 20_000

/**
 * The chart's buckets, oldest first. Bucket i starts at `from` plus i steps, as the series' points
 * do, and the last one is cut at `to`. A reading stands for what moved the line since the reading
 * before it, [that one, at): one step, but for the last reading, which is as of now. The first
 * reaches back one step.
 */
export function chartBuckets({
  series,
  from,
  to,
  bucketMs,
  readings,
}: Pick<TimeChartData, 'series' | 'from' | 'to' | 'bucketMs' | 'readings'>): ChartBucket[] {
  const start = toMs(from)
  const end = toMs(to)
  if (!(bucketMs > 0) || !(end > start)) return []
  if (readings) {
    const times = new Set<number>()
    for (const s of series) {
      for (const [t] of s.points) {
        const ms = toMs(t)
        if (ms >= start && ms <= end) times.add(ms)
      }
    }
    const sorted = [...times].sort((a, b) => a - b).slice(-MAX_BUCKETS)
    return sorted.map((at, i) => ({ from: sorted[i - 1] ?? at - bucketMs, to: at, at, end: at }))
  }
  const n = Math.ceil((end - start) / bucketMs)
  if (n > MAX_BUCKETS) return []
  return Array.from({ length: n }, (_, i) => {
    const at = start + i * bucketMs
    return { from: at, to: Math.min(at + bucketMs, end), at, end: at + bucketMs }
  })
}

/** The bucket whose point is nearest `t`: how a bucket's point, which the keys and a pick hold on to, finds its bucket. -1 without buckets. */
export function bucketAt(buckets: readonly ChartBucket[], t: number): number {
  let lo = 0
  let hi = buckets.length - 1
  if (hi < 0) return -1
  // The first bucket whose point is at or after t
  while (lo < hi) {
    const mid = (lo + hi) >> 1
    if ((buckets[mid] as ChartBucket).at < t) lo = mid + 1
    else hi = mid
  }
  const after = buckets[lo] as ChartBucket
  const before = buckets[lo - 1]
  return before && t - before.at <= after.at - t ? lo - 1 : lo
}

/**
 * The bucket whose span [from, to) holds `t`: the one its band covers there, so the one a pointer picks and
 * the tooltip names. A time before the first bucket is the first's, and the last runs to the chart's end.
 * -1 without buckets.
 *
 *     |-------|-------|-------|----|
 *     x(0)    x(1)  ^ x(2)    x(3) to
 *                   t is in bucket 1, though x(2) is nearer
 */
export function bucketUnder(buckets: readonly ChartBucket[], t: number): number {
  let lo = 0
  let hi = buckets.length - 1
  if (hi < 0) return -1
  // The last bucket that starts at or before t
  while (lo < hi) {
    const mid = (lo + hi + 1) >> 1
    if ((buckets[mid] as ChartBucket).from <= t) lo = mid
    else hi = mid - 1
  }
  return lo
}

/** The first and last buckets that overlap [from, to), or null when none does. */
export function bucketsIn(buckets: readonly ChartBucket[], from: number, to: number): [number, number] | null {
  const first = buckets.findIndex(b => b.to > from && b.from < to)
  if (first < 0) return null
  let last = first
  while (last + 1 < buckets.length && (buckets[last + 1] as ChartBucket).from < to) last++
  return [first, last]
}

/** Whether one end of a range is on another day than the other: midnight closing the first day isn't. */
export function spansDays(from: number, to: number): boolean {
  const start = dayjs(from)
  return !dayjs(to).isSame(start, 'day') && !dayjs(to).isSame(start.add(1, 'day').startOf('day'))
}

/** Whether a time is a midnight where the reader is: where one of their days starts. */
export function onMidnight(t: number): boolean {
  return dayjs(t).startOf('day').valueOf() === t
}

/**
 * The first and last day of whole days [from, to), from a local midnight to a local midnight: the midnight `to` starts
 * the day after the last, so it isn't one of them. Null when either end isn't on a local midnight. One rule for every
 * end: a date on its own names a whole day, so a range's last end is its last day; an end with a time names that
 * instant.
 */
export function dayEnds(from: number, to: number): [number, number] | null {
  if (!(to > from) || !onMidnight(from) || !onMidnight(to)) return null
  return [from, dayjs(to).subtract(1, 'day').valueOf()]
}

/**
 * Whole days [from, to) by their first and last day (dayEnds, daySpan): "6 – 7 Nov", "31 Oct – 1 Nov", "14 Aug – 11 Nov",
 * and one day alone, "7 Nov", whatever the buckets they're made of: an hour's from 11 Nov 00:00 to 13 Nov 00:00 too,
 * "11 – 12 Nov". Null when either end isn't on a local midnight: the series' days are UTC's, so in most time zones a
 * bucket or a bar of days runs from one time of day to the same time, as do By time's bars from a long drag's start,
 * wherever it starts, and each is named by its times. `date` is the drill's date format, or the tooltip's.
 */
export function wholeDays(from: number, to: number, date = DATE_FORMAT): string | null {
  const days = dayEnds(from, to)
  return days && daySpan(days[0], days[1], date)
}

/** How a span's ends are written by their times (clockEnds). */
interface ClockForm {
  /** The format of a time with its date: kept together, as the drill's words are, unless the tooltip's is given. */
  dated?: string
  /**
   * The clock times alone say which day, as on a chart of a day or in a section of the panel: no date unless the end
   * needs one.
   */
  clockOnly?: boolean
  /**
   * An end at the local midnight that closes the start's day takes its date too, where it would keep the short form: a
   * span of 24 h or more, as a span with an en dash writes it (clockSpan). An end on the start's own date still doesn't.
   */
  midnightDated?: boolean
}

/**
 * A span's two ends by their times, the one helper every span with times is written by: the start with its date, and
 * the end with its own only when it's on a later local date than the start, "12 Nov 14:15" and "15:00", "12 Nov
 * 18:30" and "13 Nov 00:30". An end exactly at midnight closes the start's day, so it keeps the short form, "12 Nov
 * 23:45" and "00:00" (spansDays), unless `midnightDated` is set and the end's local date differs from the start's
 * (clockSpan). Where the clock times alone say which day (`clockOnly`), the start has its date only when the end does:
 * "14:15" and "15:00", "23:45" and "00:00", "12 Nov 22:00" and "13 Nov 02:00". `fmt` is the clock's format.
 */
export function clockEnds(from: number, to: number, fmt = 'HH:mm', form: ClockForm = {}): [string, string] {
  const { dated = datedFormat(fmt), clockOnly = false, midnightDated = false } = form
  const later = spansDays(from, to) || (midnightDated && !dayjs(to).isSame(dayjs(from), 'day'))
  return [dayjs(from).format(later || !clockOnly ? dated : fmt), dayjs(to).format(later ? dated : fmt)]
}

/**
 * A span by its times (clockEnds), with an en dash: "12 Nov 18:30 – 13 Nov 00:30", and under 24 h ending at local
 * midnight, the short form, "12 Nov 23:45 – 00:00". A span of 24 h or more dates its end only when the end's local date
 * differs from the start's, at midnight too: "25 Oct 01:00 – 26 Oct 00:00", London's 24 h from 01:00 on the day the
 * clocks go back, a day of 25 h (UX, retake10 rulings 4a), and readings from one local midnight to the next, "12 Nov
 * 00:00 – 13 Nov 00:00"; 24 h from 00:00 that same day end on its own date, so "25 Oct 00:00 – 23:00" (UX, R11 rulings
 * i). The ends of By time's strip, which aren't a span written with a dash, keep their clock times (clockEnds).
 */
function clockSpan(from: number, to: number, fmt: string, form: ClockForm = {}): string {
  return clockEnds(from, to, fmt, { ...form, midnightDated: to - from >= DAY }).join(' – ')
}

/** Where a range of buckets ends in its words: a bucket's own end, or a reading's time. */
const endOf = (last: ChartBucket, readings?: boolean) => (readings ? last.to : last.end)

/**
 * A bucket as the tooltip gives it, or a range of them: "12 Nov 14:15 – 15:00", with the end's
 * date only when it's on another day; days by their first and last when they're whole local days
 * (wholeDays), whatever the buckets' size, "6 – 7 Nov", "11 – 12 Nov", and by their times otherwise:
 * "6 Nov 05:30 – 8 Nov 05:30". A range of readings ends at a reading's time, an instant, so it keeps
 * its times. In the drill's words: each date and time kept on one line, the en dash's spaces left to
 * break.
 */
export function spanText(first: ChartBucket, last: ChartBucket, bucketMs: number, readings?: boolean): string {
  if (first === last) return readings ? dayjs(first.at).format(datedFormat('HH:mm')) : formatBucket(first.at, bucketMs, { together: true })
  const end = endOf(last, readings)
  return (readings ? null : wholeDays(first.from, end)) ?? clockSpan(first.from, end, clock(bucketMs))
}

/**
 * Whole buckets [from, to), to the last one's own end, as a panel's header gives them: one bucket as the
 * tooltip does ("12 Nov 14:30 – 14:45"), and a range by its ends ("12 Nov 14:15 – 15:00"), or by its days
 * when they're whole local days ("11 – 12 Nov"), its length beside it (selectionLength).
 */
export function selectionText(from: number, to: number, bucketMs: number): string {
  const step = bucketMs > 0 ? bucketMs : to - from
  const first: ChartBucket = { from, to: from + step, at: from, end: from + step }
  if (to - from <= step) return spanText(first, first, step)
  const last: ChartBucket = { from: to - step, to, at: to - step, end: to }
  return spanText(first, last, step)
}

/**
 * A range of whole buckets' length, which a panel's header gives after its ends: "45 min". Null for one bucket under
 * a day; one of a day or more has its length too, as its header may give both its ends: "7 Nov · 24 h",
 * "6 Nov 05:30 – 7 Nov 05:30 · 24 h".
 */
export function selectionLength(from: number, to: number, bucketMs: number): string | null {
  const step = bucketMs > 0 ? bucketMs : to - from
  return to - from > step || step >= DAY ? lengthWords(to - from) : null
}

/**
 * The label above a range while it's picked, and its length, in the drill's words: "14:15 – 15:00 · 45 min".
 * On a chart longer than a day (`chartMs`), whose clock times alone don't say which day, the range as the
 * panel's header gives it: "13 Nov 16:00 – 20:00 · 4 h", "13 Nov 22:00 – 14 Nov 02:00 · 4 h" (spanText, which
 * selectionText is for whole buckets), as are days on any chart, and whole local days whatever the buckets' size:
 * "6 – 7 Nov · 2 days", "11 – 12 Nov · 2 days". Longer than a day less its first bucket, which starts up to a step
 * before the range asked for: a Last 24 hours chart is a day and part of a bucket, and keeps its clock times, dated
 * only past midnight (clockSpan's clockOnly): "14:15 – 15:00", "13 Nov 22:00 – 14 Nov 02:00".
 */
export function rangeLabel(first: ChartBucket, last: ChartBucket, bucketMs: number, readings?: boolean, chartMs = 0): string {
  const end = endOf(last, readings)
  const span =
    chartMs - bucketMs > DAY || (bucketMs >= DAY && !readings) || (!readings && dayEnds(first.from, end) != null)
      ? spanText(first, last, bucketMs, readings)
      : clockSpan(first.from, end, clock(bucketMs), { clockOnly: true })
  const length = lengthWords(end - first.from)
  return length ? `${span} ${afterEnds(length)}` : span
}
