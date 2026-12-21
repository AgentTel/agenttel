/**
 * A chart's drill-down: which chart's panel is open and on which buckets, as the URL holds it
 * (?drill=errors&dfrom=…&dto=…, names the right edge's: see right-edge), moving it by its own
 * length, the link that shares it, and the rule for when two counts are the same.
 */
import dayjs from 'dayjs'
import type { SloInfo, SloSeries } from '@/api/client'
import type { ChartPin, DrillListCut, DrillRequestPage, DrillTraces, DrillTracesLink } from '@/api/drill'
import type { ChartBucket } from '@/ui/timeBuckets'
import { bucketsIn, clockEnds } from '@/ui/timeBuckets'
import { toastDone } from '@/ui/toast'
import { copyWithToast } from './clipboard'
import { DATE_FORMAT, LINK_COPIED, LINK_WHAT, datedFormat, type SelectionUnit } from './drillWords'
import { DRILL_PARAMS, withoutRightEdge } from './right-edge'
import { absoluteParams, relativeOffset } from './time-range'
import { tracesPath, type TracesView } from './traces-url'

/** A chart's panel, open on whole buckets [from, to): `to` is the last bucket's own end, even while it fills up. */
export interface DrillSelection {
  /** The chart, by its name in the URL: "errors". */
  chart: string
  from: number
  to: number
}

const ISO_TIME = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})$/

/**
 * A drill end as the URL holds it, and a time a panel's read sends: in UTC, as toParam writes a range
 * ("2026-11-12T14:15:00Z"), but to the millisecond when it has one ("2026-11-12T16:02:13.418Z"). A read cut at now
 * has one, and so do the buckets of a chart whose series came back from the time it asked for, not from a bucket's
 * start (one with no buckets yet): cut to the second, the time would no longer be the read's or the chart's.
 */
export function drillTime(ms: number): string {
  return new Date(ms).toISOString().replace('.000Z', 'Z')
}

function readTime(value: string | null): number | null {
  const text = value?.trim() ?? ''
  if (!ISO_TIME.test(text) || relativeOffset(text) != null) return null
  const ms = Date.parse(text)
  return Number.isFinite(ms) ? ms : null
}

/** The drill the URL names, or null when it names none or names it wrongly. */
export function readDrill(params: URLSearchParams): DrillSelection | null {
  const chart = params.get(DRILL_PARAMS.chart)?.trim()
  const from = readTime(params.get(DRILL_PARAMS.from))
  const to = readTime(params.get(DRILL_PARAMS.to))
  if (!chart || from == null || to == null || !(to > from)) return null
  return { chart, from, to }
}

/** Writes the drill into `params`, or takes it out for null, and returns them. */
export function writeDrill(params: URLSearchParams, drill: DrillSelection | null): URLSearchParams {
  if (drill) {
    params.set(DRILL_PARAMS.chart, drill.chart)
    params.set(DRILL_PARAMS.from, drillTime(drill.from))
    params.set(DRILL_PARAMS.to, drillTime(drill.to))
  } else {
    withoutRightEdge(params)
  }
  return params
}

/**
 * A pick on a chart as whole buckets, to the last one's own end: the last bucket of a chart that ends
 * now is cut at now, and the URL keeps where it ends. Null when no bucket is in [from, to).
 */
export function snapSelection(buckets: readonly ChartBucket[], from: number, to: number): { from: number; to: number } | null {
  const picked = bucketsIn(buckets, from, to)
  if (!picked) return null
  return { from: (buckets[picked[0]] as ChartBucket).from, to: (buckets[picked[1]] as ChartBucket).end }
}

/**
 * The selection moved back (-1) or on (1) by its own length, in buckets, held inside the chart: null where
 * it can't go further, such as Later on the last bucket.
 */
export function moveSelection(
  buckets: readonly ChartBucket[],
  from: number,
  to: number,
  by: -1 | 1,
): { from: number; to: number } | null {
  const picked = bucketsIn(buckets, from, to)
  if (!picked) return null
  const n = picked[1] - picked[0] + 1
  const first = Math.min(Math.max(picked[0] + by * n, 0), buckets.length - n)
  if (first === picked[0] || first < 0) return null
  return { from: (buckets[first] as ChartBucket).from, to: (buckets[first + n - 1] as ChartBucket).end }
}

/**
 * The link to this panel, with the page's range pinned as the chart read it: a range ending now
 * ("now-24h") is resolved against the chart's own now, so the link opens the same buckets later.
 */
export function drillLink(
  origin: string,
  pathname: string,
  params: URLSearchParams,
  page: { from: string; to: string },
  chartNow: Date,
): string {
  const pinned = absoluteParams(page.from, page.to, chartNow)
  const next = new URLSearchParams(params)
  next.set('from', pinned.from)
  next.set('to', pinned.to)
  return `${origin}${pathname}?${next.toString()}`
}

/**
 * Copies a panel's link, and says so: "Link copied", or the app's own copy toast when it can't ("Couldn't
 * copy the link"), with no hint to select it, since the pinned link isn't on screen.
 */
export async function copyDrillLink(url: string): Promise<boolean> {
  const copied = await copyWithToast(url, LINK_WHAT, { hint: null, quiet: true })
  if (copied) toastDone(LINK_COPIED)
  return copied
}

/**
 * Whether two counts of requests are the same: they differ by less than half a request, or by a
 * billionth of the larger. Sums of sampling weights depend on the order they're added in.
 */
export function sameCount(a: number, b: number): boolean {
  return Math.abs(a - b) <= Math.max(0.5, 1e-9 * Math.max(Math.abs(a), Math.abs(b)))
}

// --- What a panel reads, and how it reads out ---

/**
 * The pin a drill sends for whole buckets [from, to) of the SLO series: the chart's own plan, so the drill
 * counts what the bars counted. `from` is the first bucket's start, or the chart's own `from` for its first bucket,
 * which counts only from there. `to` is the last bucket's end, cut at the chart's own `to` while it fills up.
 */
export function chartPin(
  series: Pick<SloSeries, 'from' | 'to' | 'step_seconds' | 'resolution_seconds' | 'as_of'>,
  from: number,
  to: number,
): ChartPin {
  const chartTo = Date.parse(series.to)
  return {
    from: drillTime(Math.max(from, Date.parse(series.from))),
    to: to >= chartTo ? series.to : drillTime(to),
    step: series.step_seconds,
    resolution: series.resolution_seconds,
    as_of: series.as_of,
  }
}

/** The pin as one string, for a query key and for telling one selection from another. */
export function pinKey(pin: ChartPin): string {
  return [pin.from, pin.to, pin.step, pin.resolution, pin.as_of].join('|')
}

/** The picked bars added up: what the panel's figures should come to, as the frozen chart drew them. */
export function pickedBars(buckets: SloSeries['buckets'], from: number, to: number): { total: number; bad: number } {
  let total = 0
  let bad = 0
  for (const b of buckets) {
    const at = Date.parse(b.start)
    if (at >= from && at < to) {
      total += b.total
      bad += b.bad
    }
  }
  return { total, bad }
}

/** One bucket, or a range of them. */
export function selectionUnit(from: number, to: number, stepMs: number): SelectionUnit {
  return stepMs > 0 && to - from > stepMs ? 'range' : 'bucket'
}

const MINUTE_MS = 60_000
const HOUR_MS = 60 * MINUTE_MS
/** How far back the store reads a series in minutes: a range starting earlier reads whole hours (telemetry_store/series.py). */
const MINUTE_HORIZON_MS = 7 * 24 * HOUR_MS

/**
 * Whether Zoom page to this, on one bucket of `stepMs` from `from`, gives the page shorter buckets than it, as of the
 * chart's now (`asOf`). Zoom sets the page's range to the bucket (up to now, while it fills up), and the SLO charts read
 * a range that long at their finest step for it (platform/slo/charts.py): a minute for anything up to 6 h 40 min, 5
 * minutes for 6 h, 15 for a day. But a step is never finer than the store reads from the range's start: a minute within
 * 7 days of now, an hour before. So it does, unless the bucket is already that short: a minute, or an hour starting more
 * than 7 days back.
 */
export function zoomGivesShorter(from: number, stepMs: number, asOf: number): boolean {
  return stepMs > (from >= asOf - MINUTE_HORIZON_MS ? MINUTE_MS : HOUR_MS)
}

/**
 * Where an SLO chart's buckets start: its first bucket's own start, which can be before the chart's `from`, the time
 * it counts from. The chart's `from` with no buckets.
 */
export function seriesGridStart(series: { from: string; buckets: readonly { start: string }[] }): string {
  return series.buckets[0]?.start ?? series.from
}

/** A chart's buckets, as a pick snaps to them: one every `stepMs` from `from`, the last one starting before `to`. */
export interface BucketGrid {
  from: number
  to: number
  stepMs: number
}

/**
 * A time as the API gives it, to the millisecond: its microseconds cut, never rounded, so it's on the same side of a
 * bucket's start as the API's own time.
 */
const apiTime = (iso: string) => Date.parse(iso.replace(/(\.\d{3})\d+/, '$1'))

/**
 * Whether What the agents did, stopped at its 100 rows, has a later start that lists the first row it left out
 * (`leftOut`, the 101st row read): its line then says where what came after shows. The list reads the log's oldest
 * rows from the selection's start [from, to), each one it lists, so a selection starting later lists that row when the
 * row is at or after its start and at least one of the 100 read (`read`) is before it: with none, it would read the
 * same 100 again.
 * On one bucket that start is the next bucket's, which the chart's last bucket, filling up or not, doesn't have. After
 * a drag it's the latest start of a bucket on `grid` after the drag's start and at or before the row. Each time is
 * compared at the API's own precision (apiTime).
 */
export function laterStartLists({
  unit,
  from,
  to,
  grid,
  read,
  leftOut,
}: {
  unit: SelectionUnit
  from: number
  to: number
  grid: BucketGrid
  /** The times of the 100 rows the list read and shows, as the API gives them. */
  read: readonly string[]
  /** The time of the first row the list leaves out, as the API gives it, or null with none. */
  leftOut: string | null
}): boolean {
  if (leftOut == null || !(grid.stepMs > 0)) return false
  const row = apiTime(leftOut)
  // The chart's last bucket starts here: none starts at the chart's end
  const last = grid.from + (Math.ceil((grid.to - grid.from) / grid.stepMs) - 1) * grid.stepMs
  const start = unit === 'bucket' ? to : Math.min(grid.from + Math.floor((row - grid.from) / grid.stepMs) * grid.stepMs, last)
  if (start > last || start > row || start <= from) return false
  return read.some(t => apiTime(t) < start)
}

/**
 * Whole numbers for `values` that add up to `total` exactly, each as near its share as it can be: the
 * largest remainders round up. Sampled weights are fractional, and a breakdown's rows still add up to the
 * figure it's of. For values that come to `total` give or take rounding: others are scaled to it. All zeros
 * without a positive value.
 */
export function apportion(values: readonly number[], total: number): number[] {
  const weights = values.map(v => (Number.isFinite(v) && v > 0 ? v : 0))
  const sum = weights.reduce((a, b) => a + b, 0)
  const whole = Math.max(0, Math.round(total))
  if (!(sum > 0)) return weights.map(() => 0)
  const exact = weights.map(w => (w / sum) * whole)
  const counts = exact.map(Math.floor)
  let left = whole - counts.reduce((a, b) => a + b, 0)
  // Largest remainder first; a tie goes to the larger value, then the earlier row
  const order = exact
    .map((e, i) => ({ i, rest: e - Math.floor(e) }))
    .sort((a, b) => b.rest - a.rest || (weights[b.i] as number) - (weights[a.i] as number) || a.i - b.i)
  for (const { i } of order) {
    if (left <= 0) break
    counts[i] = (counts[i] as number) + 1
    left -= 1
  }
  return counts
}

/**
 * Which limit a request list's lines name when it can't read all of its selection, and its days: the traces the
 * install keeps, or how far back one list reaches. The server says which (`cut_by`); while the install deletes
 * no traces (`kept_days` null) only the reach can.
 */
export function listCut(traces: DrillTraces): { by: DrillListCut; days: number } {
  return traces.cut_by === 'reach' || traces.kept_days == null
    ? { by: 'reach', days: traces.reach_days }
    : { by: 'kept', days: traces.kept_days }
}

/**
 * Whether a request list holds nothing because it has nothing to list: no stored span in its population, as when none
 * of its requests has a kept trace, or every one is before where the list starts (past the traces kept, or past how far
 * back one list reaches). Its lines say why; there's no list for "Showing 0 of …" to head.
 */
export function nothingToList(page: Pick<DrillRequestPage, 'spans' | 'stored'>): boolean {
  return page.spans.length === 0 && page.stored.spans === 0
}

/**
 * Where a list that starts late starts, its first minute with its date: "5 Nov 16:08". The list's line and
 * By status's row for the requests before it both name it in these words.
 */
export function listStartText(traces: DrillTraces): string {
  return clockText(Date.parse(traces.held_from), { withDate: true })
}

/**
 * A time in a panel's words: "14:30", with its date when the times around it span days or it is on another
 * day than `day`: "12 Nov 14:30", kept together on one line (datedFormat).
 */
export function clockText(t: number, { withDate = false, day, seconds = false }: { withDate?: boolean; day?: number; seconds?: boolean } = {}): string {
  const clock = seconds ? 'HH:mm:ss' : 'HH:mm'
  const dated = withDate || (day != null && !dayjs(t).isSame(dayjs(day), 'day'))
  return dayjs(t).format(dated ? datedFormat(clock) : clock)
}

/** A day in a panel's words: "12 Nov", kept together on one line. */
export function dateText(t: number): string {
  return dayjs(t).format(DATE_FORMAT)
}

/**
 * Both ends of a span in a section's words, by the one helper every span with times is written by (clockEnds): "14:30"
 * and "15:45", "23:30" and "00:00", or each with its date when the end is on a later day, "12 Nov 23:30" and "13 Nov
 * 00:45". Both ends name their date, whatever they are, when the span is 24 h or more by the clock, or covers a whole
 * local day (runs to its start's time of day a local day on, or past it): "25 Oct 00:00" and "26 Oct 00:00", never
 * "00:00" and "00:00", nor "10:00" and "10:00". The two
 * differ only where the clocks change: the day they go forward is 23 h, under 24 h by the clock but a whole local day;
 * the day they go back is 25 h, so 24 h by the clock on it is under a whole local day. Either way, dated. Otherwise an
 * end at midnight keeps the short form.
 */
export function spanEnds(from: number, to: number): [string, string] {
  if (to - from >= 24 * HOUR_MS || !dayjs(to).isBefore(dayjs(from).add(1, 'day'))) {
    const dated = datedFormat('HH:mm')
    return [dayjs(from).format(dated), dayjs(to).format(dated)]
  }
  return clockEnds(from, to, 'HH:mm', { clockOnly: true })
}

/**
 * The Traces page on a request list's own population: its tab, for the operation, the requests it served and the
 * range, as the page writes them. The range is the link's, where the list reads, as the server gives it: it starts
 * at the traces still held and reaches back at most the 7 days the Traces page lists, and a bucket still filling
 * up's ends at the chart's as_of. Nothing here rebuilds it. Only an as_of further past this browser's clock than
 * the page takes, on a browser behind the server by more than that, ends the link at the browser's now (tracesPath).
 * The slow tab's threshold is the link's too: a latency SLO's own, as its user set it ("Min Duration: 800 ms"),
 * not the histogram edge the list counts above.
 */
export function tracesHref(link: DrillTracesLink): string {
  const view: Partial<TracesView> = { tab: link.tab, service: link.service, operation: link.operation ?? '', entry: link.entry }
  if (link.min_duration != null) view.minDuration = link.min_duration
  return tracesPath(view, { from: link.from, to: link.to })
}

/**
 * The link the server gives the selection's request list (platform/slo/drill.py's _traces_link), for Open in Traces
 * while the list is still being read or its read failed, from what the breakdown already says: the SLO's service and
 * operation, its served requests when it counts those (`sliSet`, the breakdown's rule), and the errors tab, or a
 * latency SLO's slow tab at its own threshold. It runs from where the list reads (link_from): the selection's start,
 * or the first minute of the traces still held when that's later (`traces.held_from`, the breakdown's, from the same
 * traces_held as the list's), so it never asks the Traces page for more than the 7 days one list reaches back. It
 * ends where the list stops reading (link_to): the end of `to`'s minute or hour, never past the chart's as_of, which
 * then ends it as the chart gave it. Once the list is in, Open in Traces takes the list's own link (tracesHref): the
 * same, but for a minute the traces kept may have moved on between the two reads.
 */
export function listTracesLink(
  slo: Pick<SloInfo, 'service_name' | 'operation_name' | 'slo_type' | 'threshold_ms'>,
  pin: ChartPin,
  traces: Pick<DrillTraces, 'held_from'>,
  sliSet: 'served' | 'all',
): DrillTracesLink {
  const resolution = pin.resolution * 1000
  const end = Math.ceil(Date.parse(pin.to) / resolution) * resolution
  const threshold = slo.slo_type === 'latency' ? slo.threshold_ms : null
  return {
    service: slo.service_name,
    operation: slo.operation_name || null,
    entry: sliSet === 'served' ? 'served' : null,
    tab: threshold != null ? 'slow' : 'errors',
    min_duration: threshold,
    from: Date.parse(traces.held_from) > Date.parse(pin.from) ? traces.held_from : pin.from,
    to: Date.parse(pin.as_of) < end ? pin.as_of : drillTime(end),
  }
}
