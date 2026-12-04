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
 * The most rows What the agents did reads: the audit log oldest first from the selection's start, so a busy hour
 * after it can't push the selection's own rows out. When the log has more, the list says it stops there.
 */
export const ACTIVITY_LIMIT = 100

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
  /**
   * The SLO, when the chart is an SLO's: the rows that name another SLO leave (but, on a service-wide SLO's, its
   * operations' burn-rate alerts), and its corrections come.
   */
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
 * What the agents did: the audit log's first 100 rows for the service from the selection's start to an hour after
 * its end (up to now), oldest first; on an SLO's chart, those that name this SLO or none, and on a service-wide
 * SLO's the burn-rate alerts of its service's operation SLOs too, as the API keeps them (slo), so each row read is
 * one the list shows. The log's next row past them is read with them, as one row more: it's the first row the list
 * leaves out (`leftOut`). An SLO's burn-rate alerts raised before the selection, and still inside their long windows
 * at its start, come with them, since they aren't raised again there: of the 10 newest alerts before it that the API
 * keeps for this SLO (slo, without its operations' alerts, which would push its own out), those that name it (one
 * naming no SLO isn't its alert), each whose window still covers the selection's start, newest first, at most one for
 * each window, the newest; a newer one that has ended hides none still covering (UX, R6 answers).
 */
export function useDrillActivity({ service, sloId, from, to }: DrillSubject) {
  const activityTo = to + HOUR
  const activity = useQuery({
    // Two SLOs' charts of one service read different rows
    queryKey: ['drill', 'activity', service, sloId, from, to],
    queryFn: async () => {
      const read: AuditPage = await api.listAuditPage({
        service,
        slo: sloId,
        from: drillTime(from),
        to: drillTime(Math.min(activityTo, Date.now())),
        order: 'oldest',
        limit: ACTIVITY_LIMIT + 1,
      })
      return { rows: read.data.slice(0, ACTIVITY_LIMIT), next: read.data[ACTIVITY_LIMIT] ?? null }
    },
    ...AROUND_READ,
  })
  const alerts = useQuery({
    // Another SLO's newer alerts can't push this one's out of the 10
    queryKey: ['drill', 'alert', service, sloId, from],
    queryFn: () => api.listAudit({ service, slo: sloId, operation_alerts: false, action: 'burn_rate_alert', to: drillTime(from), limit: 10 }),
    enabled: sloId != null,
    ...AROUND_READ,
  })
  const read = activity.data?.rows ?? []
  const next = activity.data?.next ?? null
  const shown = new Set(read.map(e => e.id))
  // An alert isn't raised again inside its own long window, so a bucket in the middle of a burn has none of its own:
  // each one still covering its start, newest first, the newest of each window
  const earlierAlerts: { entry: AuditEntryInfo; hours: number }[] = []
  if (sloId != null) {
    const windows = new Set<number>()
    const before = (alerts.data ?? [])
      .filter(e => sloIdsOf(e).includes(sloId) && !shown.has(e.id) && Date.parse(e.timestamp) < from)
      .sort((a, b) => Date.parse(b.timestamp) - Date.parse(a.timestamp))
    for (const entry of before) {
      const hours = longWindowHours(entry, sloId)
      if (hours == null || windows.has(hours) || from - Date.parse(entry.timestamp) >= hours * HOUR) continue
      windows.add(hours)
      earlierAlerts.push({ entry, hours })
    }
  }
  const asked = sloId != null ? [activity, alerts] : [activity]
  return {
    // As the log lists them, oldest first; rows of the same time keep its order
    rows: [...read].sort((a, b) => Date.parse(a.timestamp) - Date.parse(b.timestamp)),
    /** The log has more rows in the span than the 100 read: the list stops at them. */
    more: next != null,
    /** When the first row the list leaves out is, as the API gives it, or null with none. */
    leftOut: next?.timestamp ?? null,
    /** When the 100 rows read are, as the API gives them: all of them listed, and a later start reads past them. */
    readTimes: read.map(e => e.timestamp),
    /** This SLO's alerts raised before the selection whose windows still cover its start: newest first, one a window. */
    earlierAlerts,
    /** The chart is an SLO's: the rows read name this SLO or none (slo), so the list is the SLO's, not the service's. */
    forSlo: sloId != null,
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
