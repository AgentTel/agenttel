/**
 * A chart's drill-down: which chart's panel is open and on which buckets, as the URL holds it
 * (?drill=errors&dfrom=…&dto=…), moving it by its own length, the link that shares it, and the
 * rule for when two counts are the same.
 */
import type { ChartBucket } from '@/ui/timeBuckets'
import { bucketsIn } from '@/ui/timeBuckets'
import { toastDone, toastFailed } from '@/ui/toast'
import { copyText } from './clipboard'
import { LINK_COPIED, NEEDS_UX_LINK_NOT_COPIED } from './drillWords'
import { absoluteParams, relativeOffset } from './time-range'

/** A chart's panel, open on whole buckets [from, to): `to` is the last bucket's own end, even while it fills up. */
export interface DrillSelection {
  /** The chart, by its name in the URL: "errors". */
  chart: string
  from: number
  to: number
}

/** The URL's names for the drill, beside the page's own from and to. */
export const DRILL_PARAMS = { chart: 'drill', from: 'dfrom', to: 'dto' } as const

const ISO_TIME = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})$/

/** A drill end as the URL holds it: UTC, to the millisecond only when it has one ("2026-11-12T14:15:00Z"). */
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
    for (const name of Object.values(DRILL_PARAMS)) params.delete(name)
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

/** Copies a panel's link, and says so. */
export async function copyDrillLink(url: string): Promise<boolean> {
  const copied = await copyText(url)
  if (copied) toastDone(LINK_COPIED)
  else toastFailed(NEEDS_UX_LINK_NOT_COPIED)
  return copied
}

/**
 * Whether two counts of requests are the same: they differ by less than half a request, or by a
 * billionth of the larger. Sums of sampling weights depend on the order they're added in.
 */
export function sameCount(a: number, b: number): boolean {
  return Math.abs(a - b) <= Math.max(0.5, 1e-9 * Math.max(Math.abs(a), Math.abs(b)))
}
