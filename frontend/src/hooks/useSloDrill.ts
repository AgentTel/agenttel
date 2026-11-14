import { useEffect, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { api, ResponseError, type AuditEntryInfo, type Deployment, type SloInfo, type SloSeries } from '@/api/client'
import { REQUEST_PAGE, MAX_REQUESTS, drillApi, type SloDrillGroupBy } from '@/api/drill'
import { chartPin, drillTime, pickedBars, pinKey, sameCount, selectionUnit } from '@/lib/drill'
import { sloKind } from '@/components/slo/sloText'

const HOUR = 3_600_000
/** After the selection moves, the reads of stored traces wait this long, so stepping through buckets doesn't queue them. */
export const RAW_READ_WAIT_MS = 300
/** The most deploys a page asks for: a page list this long may have left some out. */
const PAGE_DEPLOYS = 100

/**
 * What every drill read shares. A drill counts what the frozen chart counted, so nothing refreshes while
 * the panel is open; a refused read fails at once, and one turned away as busy is tried once more after
 * the 2 s it asks for.
 */
const DRILL_READ = {
  staleTime: Infinity,
  refetchInterval: false,
  refetchOnWindowFocus: false,
  refetchOnReconnect: false,
  retry: (failures: number, error: Error) => failures < 1 && error instanceof ResponseError && error.status === 429,
  retryDelay: 2000,
} as const

/** An SLO saved on a whole service: its errors come from many operations. */
export function serviceWide(slo: Pick<SloInfo, 'operation_name' | 'service_name'>): boolean {
  return !slo.operation_name || slo.operation_name === slo.service_name
}

/** What the SLO's breakdown groups by before the breakdown says so: status on an operation, else operation; duration for latency. */
export function expectedGroup(slo: SloInfo): SloDrillGroupBy {
  if (sloKind(slo) === 'latency') return 'duration'
  return serviceWide(slo) ? 'operation' : 'status'
}

/** The SLOs an audit row names in its input: one, or a list of them. */
function sloIdsOf(entry: AuditEntryInfo): string[] {
  const input = entry.input_data ?? {}
  const ids: string[] = []
  if (typeof input.slo_id === 'string') ids.push(input.slo_id)
  if (Array.isArray(input.slos)) {
    for (const s of input.slos as unknown[]) {
      const id = (s as { slo_id?: unknown } | null)?.slo_id
      if (typeof id === 'string') ids.push(id)
    }
  }
  return ids
}

/** The long window of the alert a burn-rate row raised for this SLO, in hours. */
function longWindowHours(entry: AuditEntryInfo, sloId: string): number | null {
  const input = entry.input_data ?? {}
  const own = input.slo_id === sloId ? input : (input.slos as unknown[] | undefined)?.find(s => (s as { slo_id?: unknown })?.slo_id === sloId)
  const hours = (own as { alert_window?: { long_window_hours?: unknown } } | undefined)?.alert_window?.long_window_hours
  return typeof hours === 'number' && hours > 0 ? hours : null
}

/** A row of What changed: a deploy, or a correction that overlaps the selection. */
export type ChangeRow =
  | { kind: 'deploy'; id: string; at: number; version: string; service: string }
  | { kind: 'correction'; id: string; at: number; end: number; reason: string }

/** The page's own deploys, and the range they cover, so a panel inside it doesn't ask again. */
export interface PageDeploys {
  data: Deployment[] | undefined
  from: number
  to: number
  /** When the page read them: none after this is in them. */
  readAt: number
}

export interface SloDrillInput {
  slo: SloInfo
  /** The chart, frozen while the panel is open. */
  series: SloSeries
  /** The picked buckets [from, to), `to` the last one's own end. */
  from: number
  to: number
  pageDeploys: PageDeploys
  /** Reads the chart again: once a panel, when a closed bucket's figures moved or the SLO was edited. */
  refetchChart: () => unknown
}

/**
 * The reads behind an SLO chart's drill-down panel on whole buckets [from, to): the figures and their
 * breakdown from the chart's rollups, the stored requests behind the bar, what the agents did and what
 * changed. Every read sends the chart's pin, so the panel counts what the picked bars counted.
 *
 * The chart is frozen while the panel is open. A closed bucket whose figures differ from its bar (spans
 * that came late), or an SLO edited after the chart was read, reads the chart again once, and the panel
 * follows it. The reads of stored traces wait a moment after the selection moves.
 */
export function useSloDrill({ slo, series, from, to, pageDeploys, refetchChart }: SloDrillInput) {
  const latency = sloKind(slo) === 'latency'
  const pin = chartPin(series, from, to)
  const key = pinKey(pin)
  const unit = selectionUnit(from, to, series.step_seconds * 1000)

  // ── The figures, By time, By operation and By duration: one read of the chart's rollups
  const breakdown = useQuery({
    queryKey: ['slo-drill', 'breakdown', slo.id, key],
    queryFn: () => drillApi.getSloBreakdown(slo.id, pin),
    ...DRILL_READ,
  })
  const groupBy = breakdown.data?.group_by ?? expectedGroup(slo)

  // ── The stored requests and By status, a moment after the selection last moved
  const settled = useSettled(key, RAW_READ_WAIT_MS)
  const [more, setMore] = useState({ key, limit: REQUEST_PAGE })
  const limit = more.key === key ? more.limit : REQUEST_PAGE
  const group = groupBy === 'status' ? ('status' as const) : undefined
  const requests = useQuery({
    queryKey: ['slo-drill', 'bad-requests', slo.id, key, limit, group ?? null],
    queryFn: () => drillApi.getSloBadRequests(slo.id, pin, { limit, group }),
    enabled: settled,
    // A longer list keeps the shorter one in view while it loads; another selection's never shows
    placeholderData: (previous, query) => (query?.queryKey[3] === key ? previous : undefined),
    ...DRILL_READ,
  })
  const showMore = () => setMore({ key, limit: Math.min(limit + REQUEST_PAGE, MAX_REQUESTS) })

  // ── What the agents did: the selection and the hour after, up to now; and an alert raised before it
  const activityTo = to + HOUR
  const activity = useQuery({
    // Read with the chart: a panel opened again on a chart read since reads them again too
    queryKey: ['slo-drill', 'activity', slo.service_name, from, to, series.as_of],
    queryFn: () =>
      api.listAudit({ service: slo.service_name, from: drillTime(from), to: drillTime(Math.min(activityTo, Date.now())), limit: 50 }),
    ...DRILL_READ,
  })
  const alerts = useQuery({
    queryKey: ['slo-drill', 'alert', slo.service_name, from, series.as_of],
    queryFn: () => api.listAudit({ service: slo.service_name, action: 'burn_rate_alert', to: drillTime(from), limit: 10 }),
    ...DRILL_READ,
  })
  const named = (activity.data ?? []).filter(e => {
    const ids = sloIdsOf(e)
    return ids.length === 0 || ids.includes(slo.id)
  })
  const shown = new Set(named.map(e => e.id))
  // An alert isn't raised again inside its own long window, so a bucket in the middle of a burn has none of its own
  const earlier = (alerts.data ?? [])
    .filter(e => sloIdsOf(e).includes(slo.id) && !shown.has(e.id) && Date.parse(e.timestamp) < from)
    .sort((a, b) => Date.parse(b.timestamp) - Date.parse(a.timestamp))[0]
  const earlierHours = earlier ? longWindowHours(earlier, slo.id) : null
  const earlierAlert =
    earlier && earlierHours != null && from - Date.parse(earlier.timestamp) < earlierHours * HOUR ? { entry: earlier, hours: earlierHours } : null
  const activityRows = [...named].sort((a, b) => Date.parse(a.timestamp) - Date.parse(b.timestamp))

  // ── What changed: deploys and corrections from the hour before through the selection
  const changesFrom = from - HOUR
  const fromPage =
    pageDeploys.data != null &&
    pageDeploys.data.length < PAGE_DEPLOYS &&
    changesFrom >= pageDeploys.from &&
    Math.min(to, Date.now()) <= Math.min(pageDeploys.to, pageDeploys.readAt)
  const deploys = useQuery({
    queryKey: ['slo-drill', 'deploys', slo.service_name, changesFrom, to, series.as_of],
    queryFn: () => api.listDeployments({ service: slo.service_name, from: drillTime(changesFrom), to: drillTime(Math.min(to, Date.now())) }),
    enabled: !fromPage,
    ...DRILL_READ,
  })
  const corrections = useQuery({
    queryKey: ['slo-drill', 'corrections', slo.id, changesFrom, to, series.as_of],
    queryFn: () => drillApi.getSloCorrectionWindowsIn(slo.id, drillTime(changesFrom), drillTime(Math.min(to, Date.now()))),
    ...DRILL_READ,
  })
  const deployList = fromPage ? pageDeploys.data : deploys.data
  const changeRows: ChangeRow[] = [
    // The route's end is inclusive: a deploy at the selection's end is the next one's
    ...(deployList ?? [])
      .map(d => ({ d, at: Date.parse(d.deployed_at) }))
      .filter(({ d, at }) => d.service === slo.service_name && at >= changesFrom && at < to)
      .map(({ d, at }): ChangeRow => ({ kind: 'deploy', id: d.id, at, version: d.version, service: d.service })),
    ...(corrections.data ?? [])
      .map((c): ChangeRow => ({ kind: 'correction', id: c.id, at: Date.parse(c.start), end: Date.parse(c.end), reason: c.reason }))
      .filter(c => c.kind === 'correction' && c.end > changesFrom && c.at < to),
  ].sort((a, b) => a.at - b.at)

  // ── The one reading of the chart again: late spans in a closed bucket, or an SLO edited since the chart was read
  const readAgain = useRef(false)
  useEffect(() => {
    if (readAgain.current) return
    const b = breakdown.data
    const stale = breakdown.error instanceof ResponseError && breakdown.error.status === 422 && /out of date/i.test(breakdown.error.message)
    let moved = false
    if (b && !b.in_progress) {
      const bars = pickedBars(series.buckets, from, to)
      const edited = !sameTime(b.slo_updated_at, series.slo_updated_at)
      moved = edited || !sameCount(b.figures.bad, bars.bad) || !sameCount(b.figures.total, bars.total)
    }
    if (moved || stale) {
      readAgain.current = true
      refetchChart()
    }
  }, [breakdown.data, breakdown.error, series, from, to, refetchChart])

  return {
    pin,
    from,
    to,
    unit,
    latency,
    groupBy,
    breakdown,
    requests: { query: requests, limit, settled, showMore },
    activity: {
      rows: activityRows,
      earlierAlert,
      pending: activity.isPending || alerts.isPending,
      failed: activity.isError || alerts.isError,
      retry: () => {
        if (activity.isError) void activity.refetch()
        if (alerts.isError) void alerts.refetch()
      },
      from,
      to: activityTo,
    },
    changes: {
      rows: changeRows,
      pending: (!fromPage && deploys.isPending) || corrections.isPending,
      failed: (!fromPage && deploys.isError) || corrections.isError,
      hasDeploys: changeRows.some(r => r.kind === 'deploy'),
      retry: () => {
        if (deploys.isError) void deploys.refetch()
        if (corrections.isError) void corrections.refetch()
      },
      from: changesFrom,
      to,
    },
  }
}

export type SloDrill = ReturnType<typeof useSloDrill>

/** Whether two times are the same instant, or both missing. */
function sameTime(a: string | null, b: string | null): boolean {
  if (a == null && b == null) return true
  if (a == null || b == null) return false
  return Date.parse(a) === Date.parse(b)
}

/**
 * True once `key` has held still for `ms`, and at once for the first one: a selection that moves waits a
 * moment before the reads that cost the most go out.
 */
function useSettled(key: string, ms: number): boolean {
  const [settled, setSettled] = useState(key)
  useEffect(() => {
    if (settled === key) return
    const id = window.setTimeout(() => setSettled(key), ms)
    return () => window.clearTimeout(id)
  }, [key, settled, ms])
  return settled === key
}
