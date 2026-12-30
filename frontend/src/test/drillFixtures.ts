import { isDecision, type AuditEntryInfo, type CorrectionWindowInfo, type Deployment, type SloInfo, type SloSeries } from '@/api/client'
import type { DrillRequestPage, DrillSpan, DrillTraces, DrillTracesLink, SloBreakdown, SloDrillBar } from '@/api/drill'
import { ok, type ApiStub, type StubHandler, type StubRequest } from './apiStub'

/**
 * The approved drill-down design's sample, as the API would serve it: a 99.5% availability SLO on
 * checkout's POST /payments over the last 24 hours, in 15-minute buckets, with an outage from 14:15 to
 * 15:00 on 12 Nov. Times are local, so the words read the same in any time zone.
 */

export const MIN = 60_000
export const Q = 15 * MIN
export const HOUR = 60 * MIN
export const DAY = 24 * HOUR

/** A local time on a day of November 2026. */
export const at = (day: number, h: number, m = 0, s = 0) => new Date(2026, 10, day, h, m, s).getTime()
export const iso = (ms: number) => new Date(ms).toISOString()

/** When the chart was read: its last bucket, 16:00, still filling up. */
export const AS_OF = at(12, 16, 2, 13) + 418
export const SLO_UPDATED = '2026-11-02T09:14:00Z'
const FIRST = at(11, 16)

export const paymentsSlo: SloInfo = {
  id: '01JCX7Q2M4B8T3V9K6N5R1W0YZ',
  name: 'payments-availability',
  service_name: 'checkout',
  operation_name: 'POST /payments',
  slo_type: 'availability',
  target: 0.995,
  objective: 0.995,
  threshold_ms: null,
  statement: '99.5% availability',
  statement_short: '99.5%',
  bad_noun: 'failed requests',
  window_days: 30,
  created_by: 'slo-agent',
}

export const searchSlo: SloInfo = {
  ...paymentsSlo,
  id: 'slo-search',
  name: 'search-latency',
  operation_name: 'GET /search',
  slo_type: 'latency',
  target: 300,
  objective: 0.99,
  threshold_ms: 300,
  statement: '99% of requests under 300 ms',
  statement_short: '99% under 300 ms',
  bad_noun: 'slow requests',
}

export const checkoutSlo: SloInfo = {
  ...paymentsSlo,
  id: 'slo-checkout',
  name: 'checkout availability',
  operation_name: null,
}

/** The chart's buckets: the outage's three, a quiet one at 10:00, a gap at 03:15, and the one still filling up. */
const SPECIAL: Record<number, { total: number; bad: number }> = {
  [at(12, 14, 15)]: { total: 1790, bad: 118 },
  [at(12, 14, 30)]: { total: 1812, bad: 402 },
  [at(12, 14, 45)]: { total: 1805, bad: 377 },
  [at(12, 15)]: { total: 1820, bad: 41 },
  [at(12, 10)]: { total: 1790, bad: 0 },
  [at(12, 3, 15)]: { total: 0, bad: 0 },
  [at(12, 16)]: { total: 806, bad: 3 },
}

export function chartSeries(overrides: Partial<SloSeries> = {}): SloSeries {
  const buckets: SloSeries['buckets'] = []
  for (let t = FIRST; t < AS_OF; t += Q) {
    const { total, bad } = SPECIAL[t] ?? { total: 1800, bad: (t / Q) % 4 }
    buckets.push({
      start: iso(t),
      total,
      errors: bad,
      bad,
      sli: total ? 1 - bad / total : null,
      burn_rate: total ? bad / total / 0.005 : null,
      p99_ms: total ? 250 : null,
    })
  }
  return {
    slo_id: paymentsSlo.id,
    from: iso(FIRST),
    to: iso(AS_OF),
    step_seconds: 900,
    as_of: iso(AS_OF),
    resolution_seconds: 60,
    settle_seconds: 300,
    slo_updated_at: SLO_UPDATED,
    covered_from: null,
    buckets,
    ...overrides,
  }
}

/** Bars of `seconds` from `from`, with these bad counts, each of `total` requests. */
export function bars(from: number, seconds: number, bad: number[], total = 120): SloDrillBar[] {
  return bad.map((b, i) => ({
    start: iso(from + i * seconds * 1000),
    end: iso(from + (i + 1) * seconds * 1000),
    total,
    errors: b,
    bad: b,
    sli: 1 - b / total,
    burn_rate: b / total / 0.005,
    p99_ms: 900,
  }))
}

/**
 * The stored traces frame 1's list reads: an install that keeps raw traces 7 days, so the list reads from 5 Nov
 * 16:08, well before the bucket, and nothing cut it short.
 */
export function heldTraces(overrides: Partial<DrillTraces> = {}): DrillTraces {
  return { kept_days: 7, reach_days: 7, cut_by: null, held_from: iso(at(5, 16, 8)), expired: false, partly_expired: false, ...overrides }
}

/** 14:30 to 14:45 a minute at a time: the most, 30, at 14:37. */
export const OUTAGE_MINUTES = [24, 27, 25, 29, 26, 28, 27, 30, 26, 25, 28, 27, 26, 27, 27]

/** Frame 1: 14:30 – 14:45 on POST /payments availability. */
export function breakdown(overrides: Partial<SloBreakdown> = {}): SloBreakdown {
  return {
    slo_id: paymentsSlo.id,
    from: iso(at(12, 14, 30)),
    to: iso(at(12, 14, 45)),
    as_of: iso(AS_OF),
    in_progress: false,
    settling: false,
    figures: { total: 1812, errors: 402, bad: 402, sli: 0.778146, burn_rate: 44.3709, p99_ms: 3020.11 },
    rule: { slow_over_ms: null, sli_set: 'served', entry_lookback_days: 90 },
    by_time: { bar_seconds: 60, anchored: 'epoch', bars: bars(at(12, 14, 30), 60, OUTAGE_MINUTES) },
    group_by: 'status',
    operations: null,
    durations: null,
    traces: heldTraces(),
    activity_from: null,
    slo_updated_at: SLO_UPDATED,
    ...overrides,
  }
}

const MESSAGES: [number, string][] = [
  [502, 'payment-gateway: upstream timed out'],
  [502, 'payment-gateway: upstream timed out'],
  [504, 'Gateway Timeout'],
  [500, 'CardTokenError: token expired'],
]

/** A stored request ending at `end`. */
export function span(end: number, overrides: Partial<DrillSpan> = {}): DrillSpan {
  const duration = overrides.duration_ms ?? 1211.4
  return {
    trace_id: `trace-${end}`,
    span_id: `span-${end}`,
    operation: 'POST /payments',
    span_kind: 'SERVER',
    start_time: iso(end - duration),
    end_time: iso(end),
    duration_ms: duration,
    status: 'error',
    scheme: 'http',
    code: 502,
    error: 'payment-gateway: upstream timed out',
    version: '2.3.1',
    weight: 1,
    ...overrides,
  }
}

/** The newest `n` errors before `end`, three or four seconds apart. */
export function newestErrors(end: number, n: number): DrillSpan[] {
  return Array.from({ length: n }, (_, i) => {
    const [code, message] = MESSAGES[i % MESSAGES.length] as [number, string]
    return span(end - 2000 - i * 3500, { code, error: message, duration_ms: code === 504 ? 3008 : code === 500 ? 86 : 1211.4 })
  })
}

/**
 * Frame 1's list: 20 of 402, newest first, and By status. `matched` is the list's own count of what the bars
 * count, which a closed bucket's figures must equal (or the panel reads the chart again): a test whose breakdown
 * counts another number gives its list that number too. Its `from` and `to` are the selection's pin, as the API
 * gives them. Where the list reads is its link's (`traces_link`), and Open in Traces starts and ends there: the
 * pin's ends unless `link` says otherwise, as when the list starts at the traces still held. A bucket still
 * filling up's pin ends at the chart's `to`, its as_of, and so does its link.
 */
export function requestPage({ link, ...overrides }: Partial<DrillRequestPage> & { link?: Partial<DrillTracesLink> } = {}): DrillRequestPage {
  const from = overrides.from ?? iso(at(12, 14, 30))
  const to = overrides.to ?? iso(at(12, 14, 45))
  return {
    from,
    to,
    as_of: iso(AS_OF),
    order: 'newest',
    matched: 402,
    spans: newestErrors(at(12, 14, 45), 20),
    stored: { spans: 402, weight: 402, capped: false },
    groups: {
      by: 'status',
      rows: [
        { scheme: 'http', code: 504, spans: 88, weight: 88 },
        { scheme: 'http', code: 502, spans: 291, weight: 291 },
        { scheme: 'http', code: 500, spans: 23, weight: 23 },
      ],
      unattributed: null,
    },
    traces: heldTraces(),
    limited_by: [],
    traces_link: {
      service: 'checkout',
      operation: 'POST /payments',
      entry: 'served',
      tab: 'errors',
      min_duration: null,
      from,
      to,
      ...link,
    },
    ...overrides,
  }
}

/** An audit row of checkout's at `when`. */
export function auditRow(id: string, when: number, overrides: Partial<AuditEntryInfo> = {}): AuditEntryInfo {
  return {
    id,
    agent_id: 'slo-agent',
    action_type: 'burn_rate_alert',
    description: 'POST /payments availability is burning at 25.1× over the last hour, with 88.4% of its budget left. Severity: page.',
    status: 'executed',
    timestamp: iso(when),
    actor_kind: 'agent',
    actor: 'slo-agent',
    actor_label: 'SLO agent',
    action_label: 'Raised a burn-rate alert',
    outcome: 'executed',
    service: 'checkout',
    input_data: { slo_id: paymentsSlo.id, alert_window: { long_window_hours: 1, short_window_minutes: 5 } },
    ...overrides,
  }
}

/**
 * Frame 1's activity, oldest first as the panel reads the log (order=oldest): the alert at 14:38, a row about
 * another SLO, and a person's correction at 14:52.
 */
export const OUTAGE_ACTIVITY: AuditEntryInfo[] = [
  auditRow('a-alert', at(12, 14, 38)),
  auditRow('a-other', at(12, 14, 40), {
    description: 'GET /cart availability is burning at 7× over the last hour.',
    input_data: { slo_id: 'slo-cart', alert_window: { long_window_hours: 6 } },
  }),
  auditRow('a-correction', at(12, 14, 52), correctionRow('payment-gateway outage')),
]

/** A clear of checkout's burn-rate alerts at `when`: the severities it ends for this SLO. */
export function clearRow(id: string, when: number, severities: string[], overrides: Partial<AuditEntryInfo> = {}): AuditEntryInfo {
  const entry = { slo_id: paymentsSlo.id, service: 'checkout', reason: 'stopped_firing', severities: severities.map(severity => ({ severity, fired_at: iso(when) })) }
  return auditRow(id, when, {
    action_type: 'burn_rate_alert_cleared',
    action_label: 'Cleared a burn-rate alert',
    description: 'POST /payments availability has stopped burning.',
    input_data: { ...entry, slos: [entry] },
    ...overrides,
  })
}

/** A person's correction row of this SLO's, as POST /api/slos/{id}/correction-windows writes it. */
export function correctionRow(reason: string, overrides: Partial<AuditEntryInfo> = {}): Partial<AuditEntryInfo> {
  return {
    agent_id: 'user',
    action_type: 'correction_window_created',
    description: `Correction window for SLO ${paymentsSlo.name}: ${reason}`,
    actor_kind: 'person',
    actor: 'sam',
    actor_label: 'sam',
    action_label: 'Added a correction window',
    input_data: { slo_id: paymentsSlo.id, start: iso(at(12, 14, 15)), end: iso(at(12, 15)), reason },
    ...overrides,
  }
}

export const OUTAGE_DEPLOY: Deployment = {
  id: 'dep-231',
  service: 'checkout',
  version: 'v2.3.1',
  previous_version: 'v2.3.0',
  deployed_at: iso(at(12, 14, 12, 40)),
  source: 'api',
}

export const OUTAGE_CORRECTION: CorrectionWindowInfo = {
  id: 'cw-1',
  slo_id: paymentsSlo.id,
  start: iso(at(12, 14, 15)),
  end: iso(at(12, 15)),
  reason: 'payment-gateway outage',
  created_by: 'sam',
  created_at: iso(at(12, 14, 52)),
}

/** What one selection's reads answer, by the start the pin sends. */
export interface DrillAnswers {
  breakdown?: SloBreakdown | StubHandler
  requests?: DrillRequestPage | StubHandler
  hasMore?: boolean
  activity?: AuditEntryInfo[] | StubHandler
  alerts?: AuditEntryInfo[] | StubHandler
  /** The SLO's cleared burn-rate alerts before the selection. */
  clears?: AuditEntryInfo[] | StubHandler
  deploys?: Deployment[] | StubHandler
  corrections?: CorrectionWindowInfo[] | StubHandler
}

const answer = <T,>(value: T | StubHandler | undefined, fallback: T, req: StubRequest, meta?: Record<string, unknown>) =>
  typeof value === 'function' ? (value as StubHandler)(req) : ok(value ?? fallback, meta)

/** The SLOs the API holds for these reads: checkout's, two on its operations and one on the whole service. */
const HELD_SLOS = [paymentsSlo, searchSlo, checkoutSlo]

/**
 * Whether GET /api/audit's slo keeps a row, as the API does (repositories/audit.py): its input names that SLO, in
 * slo_id or an slo_id in slos when each is a string, or names none; and for a service-wide SLO, unless
 * operation_alerts is false, a burn-rate alert, or a clear of one, naming an SLO held on one of its service's
 * operations, but a person's decision on one.
 */
function keptForSlo(entry: AuditEntryInfo, slo: string, operationAlerts: boolean): boolean {
  const input = entry.input_data ?? {}
  const listed = Array.isArray(input.slos) ? (input.slos as unknown[]).map(s => (s as { slo_id?: unknown } | null)?.slo_id) : []
  const ids = [input.slo_id, ...listed].filter((id): id is string => typeof id === 'string')
  if (ids.length === 0 || ids.includes(slo)) return true
  const whole = HELD_SLOS.find(s => s.id === slo && !s.operation_name)
  if (!operationAlerts || whole == null || !['burn_rate_alert', 'burn_rate_alert_cleared'].includes(entry.action_type) || isDecision(entry)) return false
  return HELD_SLOS.some(s => ids.includes(s.id) && s.service_name === whole.service_name && Boolean(s.operation_name))
}

/**
 * The audit log's rows as GET /api/audit answers a read of them: with slo, those it keeps for that SLO; then the
 * first `limit`, and a next cursor when there are more.
 */
export const auditPages =
  (rows: AuditEntryInfo[]): StubHandler =>
  req => {
    const slo = req.query.get('slo')
    const kept = slo == null ? rows : rows.filter(e => keptForSlo(e, slo, req.query.get('operation_alerts') !== 'false'))
    const limit = Number(req.query.get('limit') ?? 50)
    const more = kept.length > limit
    return ok(kept.slice(0, limit), { has_more: more, next_cursor: more ? 'next-page' : null })
  }

/** Rows newest first, as the API lists them with no order: by time, then the highest id first. */
const newestFirst = (rows: AuditEntryInfo[]) =>
  [...rows].sort((a, b) => Date.parse(b.timestamp) - Date.parse(a.timestamp) || (a.id < b.id ? 1 : a.id > b.id ? -1 : 0))

/**
 * The drill routes, answering each selection by the start its pin sends (`from`), and an empty answer for a
 * selection with none: a test names what each of its selections returns.
 */
export function serveDrill(api: ApiStub, bySelection: Record<number, DrillAnswers>) {
  const find = (from: string | null) => bySelection[Date.parse(from ?? '')] ?? {}
  // The audit's and the deploys' from is an hour before the selection's; the alert and clear reads' to is its start
  const findBefore = (from: string | null) => bySelection[Date.parse(from ?? '') + HOUR] ?? {}
  api.use({
    'GET /api/slos/:id/breakdown': req => answer(find(req.query.get('from')).breakdown, breakdown(), req),
    'GET /api/slos/:id/bad-requests': req => {
      const a = find(req.query.get('from'))
      // A selection with no list of its own gets frame 1's, counting what its breakdown counts, as the API's two reads agree
      const fallback = requestPage(typeof a.breakdown === 'object' ? { matched: a.breakdown.figures.bad } : {})
      return answer(a.requests, fallback, req, { limit: Number(req.query.get('limit')), has_more: a.hasMore ?? false })
    },
    'GET /api/slos/:id/correction-windows': req => answer(findBefore(req.query.get('from')).corrections, [], req),
    'GET /api/deployments': req => answer(findBefore(req.query.get('from')).deploys, [], req),
    // The audit reads answer as the API pages the selection's log, the alert and clear reads' newest first as they ask with no
    // order; a test's own handler answers as it says
    'GET /api/audit': req => {
      const action = req.query.get('action')
      if (action === 'burn_rate_alert' || action === 'burn_rate_alert_cleared') {
        const { alerts, clears } = find(req.query.get('to'))
        const rows = action === 'burn_rate_alert' ? alerts : clears
        return typeof rows === 'function' ? rows(req) : auditPages(newestFirst(rows ?? []))(req)
      }
      const activity = find(req.query.get('from')).activity
      return typeof activity === 'function' ? activity(req) : auditPages(activity ?? [])(req)
    },
  })
}
