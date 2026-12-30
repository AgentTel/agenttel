import { useQuery } from '@tanstack/react-query'
import { api, isDecision, ResponseError, type AuditEntryInfo, type AuditPage, type Deployment } from '@/api/client'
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
 * The most alerts before the selection an SLO's drill reads, newest first. A burn that keeps coming back raises its alert
 * again after each clear, every few minutes at critical, so the read has room for many that cleared: one still open that
 * was raised before them is read too.
 */
const ALERTS_BEFORE = 50
/**
 * The most clears before the selection it reads, newest first. A clear ends alerts that were open, so about as many
 * cleared since the oldest of those alerts as were raised; the rest is room for asks and decisions about clears.
 */
const CLEARS_BEFORE = 100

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
   * operations' burn-rate alerts and their clears), and its corrections come.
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

/** What a burn-rate row's input says of this SLO: the row's own fields when it's the worst one, else its entry in slos. */
function ownInput(entry: AuditEntryInfo, sloId: string): unknown {
  const input = entry.input_data ?? {}
  if (input.slo_id === sloId) return input
  return Array.isArray(input.slos) ? (input.slos as unknown[]).find(s => (s as { slo_id?: unknown } | null)?.slo_id === sloId) : undefined
}

/** The long window of the alert a burn-rate row raised for this SLO, in hours. */
function longWindowHours(entry: AuditEntryInfo, sloId: string): number | null {
  const hours = (ownInput(entry, sloId) as { alert_window?: { long_window_hours?: unknown } } | undefined)?.alert_window?.long_window_hours
  return typeof hours === 'number' && hours > 0 ? hours : null
}

/**
 * Whether one of `clears` ended the alert a burn-rate row raised for this SLO before `from`: it ran after the alert and
 * names the alert's severity for this SLO. A clear only recorded (record-only) ends only an alert only recorded: one
 * really raised is still out. One asked for, decided on by a person, refused or failed ended nothing itself.
 */
function clearedBefore(alert: AuditEntryInfo, clears: AuditEntryInfo[], sloId: string, from: number): boolean {
  const severity = (ownInput(alert, sloId) as { severity?: unknown } | undefined)?.severity
  const raisedAt = Date.parse(alert.timestamp)
  return clears.some(clear => {
    const at = Date.parse(clear.timestamp)
    if (at <= raisedAt || at >= from || isDecision(clear)) return false
    if (clear.outcome !== 'executed' && !(clear.outcome === 'skipped' && alert.outcome === 'skipped')) return false
    const ended = (ownInput(clear, sloId) as { severities?: unknown } | undefined)?.severities
    return Array.isArray(ended) && (ended as unknown[]).some(s => (s as { severity?: unknown } | null)?.severity === severity)
  })
}

/**
 * What the agents did: the audit log's first 100 rows for the service from the selection's start to an hour after
 * its end (up to now), oldest first; on an SLO's chart, those that name this SLO or none, and on a service-wide
 * SLO's the burn-rate alerts of its service's operation SLOs, and their clears, too, as the API keeps them (slo), so
 * each row read is one the list shows. The log's next row past them is read with them, as one row more: it's the first row the list
 * leaves out (`leftOut`). An SLO's burn-rate alerts raised before the selection, still inside their long windows at
 * its start and not cleared by then, come with them, since an alert isn't raised again inside its window while it stays
 * open: of the 50 newest alerts before it that the API keeps for this SLO (slo, without its operations' alerts, which
 * would push its own out), those that name it (one naming no SLO isn't its alert), each whose window still covers the
 * selection's start, newest first, at most one for each window, the newest; a newer one that has ended hides none still
 * covering. One whose severity cleared after it and before the selection's start is over, and a burn that came back
 * raised a new alert, so it's left out (the clears are read beside the alerts). One that clears after the selection's
 * start is still listed: it can be raised again inside its window from then on.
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
    // Another SLO's newer alerts can't push this one's out of the 50
    queryKey: ['drill', 'alert', service, sloId, from],
    queryFn: () => api.listAudit({ service, slo: sloId, operation_alerts: false, action: 'burn_rate_alert', to: drillTime(from), limit: ALERTS_BEFORE }),
    enabled: sloId != null,
    ...AROUND_READ,
  })
  const clears = useQuery({
    queryKey: ['drill', 'cleared', service, sloId, from],
    queryFn: () =>
      api.listAudit({ service, slo: sloId, operation_alerts: false, action: 'burn_rate_alert_cleared', to: drillTime(from), limit: CLEARS_BEFORE }),
    enabled: sloId != null,
    ...AROUND_READ,
  })
  const read = activity.data?.rows ?? []
  const next = activity.data?.next ?? null
  const shown = new Set(read.map(e => e.id))
  // An alert isn't raised again inside its own long window while it stays open, so a bucket in the middle of a burn has
  // none of its own: each one still covering its start and not cleared by then, newest first, the newest of each window.
  // None until the clears are read: one that cleared would show until then
  const earlierAlerts: { entry: AuditEntryInfo; hours: number }[] = []
  if (sloId != null && clears.data != null) {
    const windows = new Set<number>()
    const before = (alerts.data ?? [])
      .filter(e => sloIdsOf(e).includes(sloId) && !shown.has(e.id) && Date.parse(e.timestamp) < from)
      .sort((a, b) => Date.parse(b.timestamp) - Date.parse(a.timestamp))
    for (const entry of before) {
      const hours = longWindowHours(entry, sloId)
      if (hours == null || windows.has(hours) || from - Date.parse(entry.timestamp) >= hours * HOUR) continue
      if (clearedBefore(entry, clears.data, sloId, from)) continue
      windows.add(hours)
      earlierAlerts.push({ entry, hours })
    }
  }
  const asked = sloId != null ? [activity, alerts, clears] : [activity]
  return {
    // As the log lists them, oldest first; rows of the same time keep its order
    rows: [...read].sort((a, b) => Date.parse(a.timestamp) - Date.parse(b.timestamp)),
    /** The log has more rows in the span than the 100 read: the list stops at them. */
    more: next != null,
    /** When the first row the list leaves out is, as the API gives it, or null with none. */
    leftOut: next?.timestamp ?? null,
    /** When the 100 rows read are, as the API gives them: all of them listed, and a later start reads past them. */
    readTimes: read.map(e => e.timestamp),
    /** This SLO's alerts raised before the selection, open at its start, whose windows still cover it: newest first, one a window. */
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
