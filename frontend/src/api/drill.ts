/**
 * A chart's drill-down: what happened in a bucket or a range of whole buckets of an SLO chart. Mirrors the
 * backend's drill shapes (models/drill.py and the SLO drill routes). Every read sends the chart's pin back,
 * so it counts exactly what the picked bars counted.
 */
import { request, requestEnvelope, type CorrectionWindowInfo } from './client'

/**
 * Where a drill reads: the picked buckets [from, to) and the plan the chart read them with. `to` is the
 * last bucket's end, but never past the chart's own `to`.
 */
export interface ChartPin {
  from: string
  to: string
  /** The chart's step, in seconds. */
  step: number
  /** The chart's resolution, in seconds. */
  resolution: number
  /** The chart's as_of, as it gave it. */
  as_of: string
}

/** A selection's counts, as the chart's bucket has them. Sampling-weighted, so they can be fractional. */
export interface SloDrillFigures {
  total: number
  errors: number
  /** What counts against the SLO: failed requests, or those over the threshold. */
  bad: number
  /** Null without requests. */
  sli: number | null
  burn_rate: number | null
  p99_ms: number | null
}

/** One bar of By time. */
export interface SloDrillBar extends SloDrillFigures {
  start: string
  end: string
}

/**
 * The selection a step finer: at most 60 bars that add up to the figures. `anchored: "epoch"` when the bars' width
 * divides the chart's step, one bar a cell; `"from"` otherwise (a drag of more than 60 buckets, or a step that isn't
 * one of the widths), the bars starting where the selection's first bucket does, the last one shorter. An SLO chart's
 * first bucket counts from inside itself, so the first bar can be shorter too.
 */
export interface SloDrillByTime {
  /** Only ever 60, 300, 900, 3600, 21600 or 86400, or a whole number of days. */
  bar_seconds: number
  anchored: 'epoch' | 'from'
  bars: SloDrillBar[]
}

export type SloDrillGroupBy = 'status' | 'operation' | 'duration'

/** A service-wide SLO's operations, each counted by the SLO's rule; the top 50 by bad, the rest folded. */
export interface SloDrillOperations {
  rows: { operation: string; total: number; bad: number; sli: number | null }[]
  others: { operations: number; total: number; bad: number } | null
}

/**
 * One band of a latency SLO's slow requests. The labels are round values ("300 ms to 1 s"); the counts are
 * cut at the histogram edges just above them. `to` is null on the last band ("Over 3 s").
 */
export interface SloDrillDurationBand {
  label_from_ms: number
  label_to_ms: number | null
  from_ms: number
  to_ms: number | null
  bad: number
}

/** Which limit made a request list start after its selection's start. */
export type DrillListCut = 'kept' | 'reach'

/** The stored traces a selection's request list reads, as of the request's own clock. */
export interface DrillTraces {
  /** How many days the install keeps raw traces; null while it deletes none. */
  kept_days: number | null
  /** How many days back from the selection's end one list reaches: 7. */
  reach_days: number
  /** What made the list start late: the traces kept, or the list's reach; null when neither did. */
  cut_by: DrillListCut | null
  /** The first minute the list reads. */
  held_from: string
  /** Nothing of the selection is held. */
  expired: boolean
  /** `held_from` falls inside it. */
  partly_expired: boolean
}

/**
 * GET /slos/{id}/breakdown: the selection's figures and how they split, from one read of the chart's rollups, and on
 * a bucket still filling up, of the stored traces for its cell holding as_of.
 */
export interface SloBreakdown {
  slo_id: string
  from: string
  to: string
  as_of: string
  /** The last bucket picked was still filling up at as_of: its cell holding as_of is counted to as_of, from the stored traces. */
  in_progress: boolean
  /** It closed so lately that late spans can still land in it. */
  settling: boolean
  figures: SloDrillFigures
  rule: {
    /** The histogram edge a latency SLO counts "slow" above: 304.437 for 300 ms. */
    slow_over_ms: number | null
    sli_set: 'served' | 'all'
    /** How many days back the store looked to decide `sli_set`; null when it decided nothing, as with no buckets. */
    entry_lookback_days: number | null
  }
  by_time: SloDrillByTime
  group_by: SloDrillGroupBy
  /** When `group_by` is "operation". */
  operations: SloDrillOperations | null
  /** When `group_by` is "duration". */
  durations: SloDrillDurationBand[] | null
  traces: DrillTraces
  /** Where the audit log starts, when it doesn't reach back to `from`; null when it does. */
  activity_from: string | null
  slo_updated_at: string | null
}

/** One stored request behind the bar. A row opens its trace. */
export interface DrillSpan {
  trace_id: string
  span_id: string
  operation: string
  span_kind: string
  start_time: string
  end_time: string
  duration_ms: number
  /** error: the SLI counted it as failed. */
  status: 'ok' | 'error' | 'unset'
  /**
   * The status code By status counts it under, as its rows name one: its gRPC code over an HTTP code it also has,
   * else its HTTP code. Both null: no status code.
   */
  scheme: DrillStatusGroup['scheme']
  code: DrillStatusGroup['code']
  /** Under 140 characters: the status message, else the first exception's message or type. */
  error: string | null
  version: string | null
  weight: number
}

/** One status code's requests. Scheme and code null: no status code. */
export interface DrillStatusGroup {
  scheme: 'http' | 'grpc' | null
  code: number | null
  spans: number
  weight: number
}

/** Why a request list can't cover every request its bars count, in the order the panel words them. */
export type DrillLimit = 'expired' | 'expired_before' | 'uncounted' | 'capped' | 'sampled' | 'not_kept'

/**
 * The Traces page's URL params for the list's own population (lib/traces-url.ts reads the same names). `from` and
 * `to` are where the list reads, so Open in Traces takes them as they are. Only a `to` further past the browser's
 * clock than the Traces page takes is cut, at the browser's now (lib/traces-url.ts). Until the list is in, or when its
 * read fails, Open in Traces has the same link built from the breakdown's traces and rule (lib/drill.ts's
 * listTracesLink).
 */
export interface DrillTracesLink {
  service: string
  /** Null for the whole service, as the all tab always is. */
  operation: string | null
  /** "served" when the SLO counts the requests its service served (its entry spans); null when it counts every span. */
  entry: 'served' | null
  /** all: a service chart's list of every request (match=all), which names no operation. */
  tab: 'all' | 'errors' | 'slow'
  /**
   * The slow tab's threshold: a latency SLO's own, as its user set it (300 for 300 ms), though its list counts above
   * the top of that histogram bucket (`rule.slow_over_ms`, 304.437), so the tab can also hold the few requests in
   * between; a service chart's, the top of its p99's histogram bucket at full precision.
   */
  min_duration: number | null
  /** The list's start: the selection's, or `traces.held_from` when that's later. */
  from: string
  /** The list's end: the selection's end rounded up to the chart's resolution, never past the chart's as_of. */
  to: string
}

/** GET /slos/{id}/bad-requests: the newest (or slowest) stored requests behind the bar, and By status. */
export interface DrillRequestPage {
  /**
   * The selection's pin, as sent. Where the list reads is `traces_link.from` and `.to`: later than `from` when the
   * traces still held start later, and no later than the chart's as_of.
   */
  from: string
  to: string
  as_of: string
  order: 'newest' | 'slowest'
  /** The bars' count of the list's population, as the figures count it, for the coverage check: never printed. */
  matched: number
  spans: DrillSpan[]
  /** The stored spans the list chooses from; null counts when counting them ran out of time. */
  stored: { spans: number | null; weight: number | null; capped: boolean }
  /** By status, from the same scan, with what it can't attribute and why. */
  groups: {
    by: 'status'
    rows: DrillStatusGroup[]
    unattributed: { weight: number; reason: DrillLimit } | null
  } | null
  traces: DrillTraces
  /** Every reason that applies, in order; empty when the list reaches every request the bars count. */
  limited_by: DrillLimit[]
  traces_link: DrillTracesLink
}

export interface DrillRequestPageMeta {
  limit: number
  has_more: boolean
}

/** The lengths a request list can be: "Show 20 more" adds 20, up to 100. */
export const REQUEST_PAGE = 20
export const MAX_REQUESTS = 100

/** The pin as a query string's params, in the order the routes list them. */
export function pinParams(pin: ChartPin): URLSearchParams {
  return new URLSearchParams({
    from: pin.from,
    to: pin.to,
    step: String(pin.step),
    resolution: String(pin.resolution),
    as_of: pin.as_of,
  })
}

export interface BadRequestsParams {
  limit: number
  order?: 'newest' | 'slowest'
  /** A named row of a service-wide SLO's By operation. Left out or '', the SLO's own requests. */
  operation?: string
  /** Also return By status, from the same scan. */
  group?: 'status'
}

export const drillApi = {
  /** The selection's figures, By time, and By operation or By duration. */
  getSloBreakdown: (sloId: string, pin: ChartPin) =>
    request<SloBreakdown>(`/slos/${encodeURIComponent(sloId)}/breakdown?${pinParams(pin).toString()}`),

  /** The stored requests behind the bar, and By status with `group`. `meta.has_more` says whether a longer list has more. */
  getSloBadRequests: async (sloId: string, pin: ChartPin, params: BadRequestsParams) => {
    const sp = pinParams(pin)
    sp.set('limit', String(params.limit))
    if (params.order) sp.set('order', params.order)
    if (params.operation) sp.set('operation', params.operation)
    if (params.group) sp.set('group', params.group)
    const { data, meta } = await requestEnvelope<DrillRequestPage, Partial<DrillRequestPageMeta>>(
      `/slos/${encodeURIComponent(sloId)}/bad-requests?${sp.toString()}`,
    )
    return { page: data, hasMore: meta?.has_more === true }
  },

  /** The SLO's correction windows that overlap [from, to). */
  getSloCorrectionWindowsIn: (sloId: string, from: string, to: string) =>
    request<CorrectionWindowInfo[]>(
      `/slos/${encodeURIComponent(sloId)}/correction-windows?${new URLSearchParams({ from, to }).toString()}`,
    ),
}

