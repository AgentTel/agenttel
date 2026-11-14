import { useQuery } from '@tanstack/react-query'
import { api, ResponseError, type AuditEntryInfo, type AuditPage, type Deployment } from '@/api/client'
import { drillApi } from '@/api/drill'
import { drillTime } from '@/lib/drill'

/**
 * What any chart's drill-down panel shows beside its own figures: what the agents did over the selection and
 * the hour after it, and what changed in the hour before it. Keyed by the service, the SLO when the chart is an
 * SLO's, and the selection, so a panel on another chart of the same service reads them the same way.
 */

const HOUR = 3_600_000
/** The most deploys a page asks for: a page list this long may have left some out. */
const PAGE_DEPLOYS = 100
/**
 * The audit log comes newest first, a page at a time: the panel reads on until it reaches the selection's start,
 * so a busy hour after it can't push the selection's own rows out. The most the API gives a page, and the most
 * pages read.
 */
export const AUDIT_PAGE = 200
export const AUDIT_PAGES = 5

/**
 * What every drill read shares. A drill counts what the frozen chart counted, so nothing refreshes while
 * the panel is open; a refused read fails at once, and one turned away as busy is tried once more after
 * the 2 s it asks for.
 */
export const DRILL_READ = {
  staleTime: Infinity,
  refetchInterval: false,
  refetchOnWindowFocus: false,
  refetchOnReconnect: false,
  retry: (failures: number, error: Error) => failures < 1 && error instanceof ResponseError && error.status === 429,
  retryDelay: 2000,
} as const

/**
 * The reads around the selection hold still while the panel is open, moving back to a selection included, and
 * aren't read again when the chart is (they don't count from it). A panel opened again reads them again: the
 * hour after a recent bucket may have more in it by then.
 */
const AROUND_READ = { ...DRILL_READ, refetchOnMount: 'always' } as const

/** The selection a panel is on, and whose chart it is. */
export interface DrillSubject {
  service: string
  /** The SLO, when the chart is an SLO's: the rows that name another SLO leave, and its corrections come. */
  sloId?: string
  /** The picked buckets [from, to), `to` the last one's own end. */
  from: number
  to: number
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

/**
 * What the agents did: the audit log's rows for the service from the selection's start to an hour after its end
 * (up to now), oldest first; on an SLO's chart, those that name this SLO or none. An SLO's burn-rate alert raised
 * before the selection, and still inside its long window, comes with them, since it isn't raised again there.
 */
export function useDrillActivity({ service, sloId, from, to }: DrillSubject) {
  const activityTo = to + HOUR
  const activity = useQuery({
    queryKey: ['drill', 'activity', service, from, to],
    queryFn: async () => {
      // One range for every page, as its cursor asks
      const range = { service, from: drillTime(from), to: drillTime(Math.min(activityTo, Date.now())), limit: AUDIT_PAGE }
      const rows: AuditEntryInfo[] = []
      let cursor: string | null = null
      for (let page = 0; page < AUDIT_PAGES; page++) {
        const read: AuditPage = await api.listAuditPage(cursor ? { ...range, cursor } : range)
        rows.push(...read.data)
        cursor = read.meta.next_cursor
        if (!cursor) return { rows, complete: true }
      }
      return { rows, complete: false }
    },
    ...AROUND_READ,
  })
  const alerts = useQuery({
    queryKey: ['drill', 'alert', service, sloId, from],
    queryFn: () => api.listAudit({ service, action: 'burn_rate_alert', to: drillTime(from), limit: 10 }),
    enabled: sloId != null,
    ...AROUND_READ,
  })
  const read = activity.data?.rows ?? []
  const named = read.filter(e => {
    if (sloId == null) return true
    const ids = sloIdsOf(e)
    return ids.length === 0 || ids.includes(sloId)
  })
  const shown = new Set(named.map(e => e.id))
  // An alert isn't raised again inside its own long window, so a bucket in the middle of a burn has none of its own
  const earlier =
    sloId == null
      ? undefined
      : (alerts.data ?? [])
          .filter(e => sloIdsOf(e).includes(sloId) && !shown.has(e.id) && Date.parse(e.timestamp) < from)
          .sort((a, b) => Date.parse(b.timestamp) - Date.parse(a.timestamp))[0]
  const earlierHours = earlier && sloId != null ? longWindowHours(earlier, sloId) : null
  const earlierAlert =
    earlier && earlierHours != null && from - Date.parse(earlier.timestamp) < earlierHours * HOUR ? { entry: earlier, hours: earlierHours } : null
  const asked = sloId != null ? [activity, alerts] : [activity]
  // Too many rows for the pages read: the oldest one read is where the list starts
  const cutAt = activity.data && !activity.data.complete && read.length ? Math.min(...read.map(e => Date.parse(e.timestamp))) : null
  return {
    rows: [...named].sort((a, b) => Date.parse(a.timestamp) - Date.parse(b.timestamp)),
    cutAt,
    earlierAlert,
    pending: asked.some(q => q.isPending),
    failed: asked.some(q => q.isError),
    retry: () => {
      for (const q of asked) if (q.isError) void q.refetch()
    },
    from,
    to: activityTo,
  }
}

export type DrillActivity = ReturnType<typeof useDrillActivity>

/** A row of What changed: a deploy, or a correction that overlaps the selection. */
export type ChangeRow =
  | { kind: 'deploy'; id: string; at: number; version: string; service: string }
  | { kind: 'correction'; id: string; at: number; end: number; reason: string }

/** The page's own deploys, and the range they cover, so a panel inside it doesn't ask again. */
export interface PageDeploys {
  data: Deployment[] | undefined
  /** Still being read: whether the panel needs its own read waits for them. */
  pending: boolean
  from: number
  to: number
  /** When the page read them: none after this is in them. */
  readAt: number
}

/**
 * What changed, from an hour before the selection to its end: the service's deploys, from the page's own list
 * when it covers that, and on an SLO's chart the SLO's corrections that overlap it, in time order.
 */
export function useDrillChanges({ service, sloId, from, to }: DrillSubject, pageDeploys: PageDeploys) {
  const changesFrom = from - HOUR
  const fromPage =
    pageDeploys.data != null &&
    pageDeploys.data.length < PAGE_DEPLOYS &&
    changesFrom >= pageDeploys.from &&
    Math.min(to, Date.now()) <= Math.min(pageDeploys.to, pageDeploys.readAt)
  // A link opened cold has the page's deploys still coming: wait for them rather than read the same ones
  const deploys = useQuery({
    queryKey: ['drill', 'deploys', service, changesFrom, to],
    queryFn: () => api.listDeployments({ service, from: drillTime(changesFrom), to: drillTime(Math.min(to, Date.now())) }),
    enabled: !fromPage && !pageDeploys.pending,
    ...AROUND_READ,
  })
  const corrections = useQuery({
    queryKey: ['drill', 'corrections', sloId, changesFrom, to],
    queryFn: () => drillApi.getSloCorrectionWindowsIn(sloId as string, drillTime(changesFrom), drillTime(Math.min(to, Date.now()))),
    enabled: sloId != null,
    ...AROUND_READ,
  })
  const deployList = fromPage ? pageDeploys.data : deploys.data
  const rows: ChangeRow[] = [
    // The route's end is inclusive: a deploy at the selection's end is the next one's
    ...(deployList ?? [])
      .map(d => ({ d, at: Date.parse(d.deployed_at) }))
      .filter(({ d, at }) => d.service === service && at >= changesFrom && at < to)
      .map(({ d, at }): ChangeRow => ({ kind: 'deploy', id: d.id, at, version: d.version, service: d.service })),
    ...(sloId == null ? [] : (corrections.data ?? []))
      .map((c): ChangeRow => ({ kind: 'correction', id: c.id, at: Date.parse(c.start), end: Date.parse(c.end), reason: c.reason }))
      .filter(c => c.kind === 'correction' && c.end > changesFrom && c.at < to),
  ].sort((a, b) => a.at - b.at)
  const asked = [...(fromPage ? [] : [deploys]), ...(sloId != null ? [corrections] : [])]
  return {
    rows,
    pending: pageDeploys.pending || asked.some(q => q.isPending),
    failed: asked.some(q => q.isError),
    hasDeploys: rows.some(r => r.kind === 'deploy'),
    retry: () => {
      for (const q of asked) if (q.isError) void q.refetch()
    },
    from: changesFrom,
    to,
  }
}

export type DrillChanges = ReturnType<typeof useDrillChanges>
