/**
 * The Traces page's URL: its tab and filters by the names the page reads, beside the app's from and to.
 * The page reads and writes its URL here, and Open in Traces builds its link here, so the link lands on the
 * URL the page would write itself: /traces?from=…&to=…&tab=errors&service=checkout&operation=POST+%2Fpayments&entry=served
 */
import { CLOCK_SKEW_MS, parseTimeParam } from './time-range'

export type TracesTab = 'all' | 'slow' | 'errors'

/** Entry spans only: the requests a service served, as an SLO counts them (GET /traces/errors?entry=served). */
export type TracesEntry = 'served'

/** The page's tab and filters. The range isn't here: it's the app's, in from and to. */
export interface TracesView {
  tab: TracesTab
  /** '' for every service. */
  service: string
  /** '' for every operation. Only the slow and errors tabs filter by it, and only with a service: it's one service's. */
  operation: string
  /** Only the slow and errors tabs filter by it. */
  entry: TracesEntry | null
  /** Narrows the rows shown, on the page: '' for none. */
  traceId: string
  /** The slow tab's threshold in ms, at the precision the link gave it. */
  minDuration: number
}

export const DEFAULT_MIN_DURATION_MS = 1000

const TABS: readonly TracesTab[] = ['all', 'slow', 'errors']

/** The URL's names, beside from and to: the names a drill's traces_link uses for the same filters. */
const PARAMS = {
  tab: 'tab',
  service: 'service',
  operation: 'operation',
  entry: 'entry',
  traceId: 'trace_id',
  minDuration: 'min_duration',
} as const

/** Whether a tab lists spans, so the operation and entry filters apply to it. */
export function filtersSpans(tab: TracesTab): boolean {
  return tab !== 'all'
}

/**
 * The view a URL names; what's missing or can't be read is the page's default. An operation without its service
 * names none: the server lists an operation only of a service, so the page neither asks for it nor shows it.
 */
export function readTracesView(params: URLSearchParams): TracesView {
  const tab = params.get(PARAMS.tab)
  const service = params.get(PARAMS.service) ?? ''
  return {
    tab: TABS.find(t => t === tab) ?? 'all',
    service,
    operation: service ? (params.get(PARAMS.operation) ?? '') : '',
    entry: params.get(PARAMS.entry) === 'served' ? 'served' : null,
    traceId: params.get(PARAMS.traceId) ?? '',
    minDuration: Number(params.get(PARAMS.minDuration)) || DEFAULT_MIN_DURATION_MS,
  }
}

/**
 * Writes the view into `params` after what they already hold (the range), leaving out what's at its default
 * or doesn't apply to its tab, or an operation without its service, and returns them. The threshold keeps the
 * precision the link gave it: a latency SLO's as its user set it ("1.27"), a service chart's in full
 * ("304.4370214406966").
 */
export function writeTracesView(params: URLSearchParams, view: TracesView): URLSearchParams {
  const spans = filtersSpans(view.tab)
  if (view.tab !== 'all') params.set(PARAMS.tab, view.tab)
  if (view.service) params.set(PARAMS.service, view.service)
  if (spans && view.service && view.operation) params.set(PARAMS.operation, view.operation)
  if (spans && view.entry) params.set(PARAMS.entry, view.entry)
  if (view.traceId) params.set(PARAMS.traceId, view.traceId)
  if (view.tab === 'slow' && view.minDuration !== DEFAULT_MIN_DURATION_MS) params.set(PARAMS.minDuration, String(view.minDuration))
  return params
}

/**
 * A range's end as a link can give it to the page: as it is, unless it's further past this browser's clock than
 * the page takes (CLOCK_SKEW_MS), when the page would say the range ends in the future, as it does on a browser
 * behind the server by more than that. Then it ends at the browser's now, to the second.
 */
function endFor(to: string, now: number): string {
  const end = parseTimeParam(to, new Date(now))
  if (!end || end.getTime() <= now + CLOCK_SKEW_MS) return to
  return new Date(Math.floor(now / 1000) * 1000).toISOString().replace('.000Z', 'Z')
}

/**
 * A link to the Traces page on this view and range: what isn't given is the page's default. The range is kept as
 * it's given, its end too unless the page wouldn't take it on this browser's clock (endFor).
 */
export function tracesPath(view: Partial<TracesView>, range?: { from: string; to: string }, now: number = Date.now()): string {
  const params = new URLSearchParams()
  if (range) {
    params.set('from', range.from)
    params.set('to', endFor(range.to, now))
  }
  const qs = writeTracesView(params, { ...readTracesView(new URLSearchParams()), ...view }).toString()
  return qs ? `/traces?${qs}` : '/traces'
}
