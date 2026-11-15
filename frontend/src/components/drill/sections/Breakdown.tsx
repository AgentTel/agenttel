import { ResponseError, type SloInfo } from '@/api/client'
import type { DrillRequestPage, SloBreakdown } from '@/api/drill'
import { thresholdText } from '@/components/slo/sloText'
import type { SloDrill } from '@/hooks/useSloDrill'
import { apportion, listCut, listStartText, sameCount } from '@/lib/drill'
import {
  BY_DURATION,
  BY_OPERATION,
  BY_STATUS,
  NEEDS_UX_TOO_MANY_TO_SORT_BUCKET,
  NO_TRACE_KEPT_ROW,
  TRACES_EXPIRED_ROW,
  allOf,
  badWords,
  bandBetween,
  bandOver,
  notListedRow,
  otherOperations,
  statusLabel,
  tooManyToSort,
  withUnit,
} from '@/lib/drillWords'
import { formatMs, formatWhole } from '@/lib/format'
import { BreakdownRows, DrillSection, EmptyLine, FailedLine, PendingLine, type BreakdownRow } from './parts'

/** A read refused as too costly for its range: the envelope's own error, not a route's refusal. */
export function tooCostly(error: unknown): boolean {
  return error instanceof ResponseError && error.status === 422 && typeof error.body?.error === 'string'
}

/**
 * Rows in whole numbers. When the rows come to the figure they're of (sampled weights are fractional), their
 * counts add up to it, the largest remainders rounding up. On a bucket still filling up (`live`) the figure counts
 * to the chart's as_of, and rows counted a moment apart from it are scaled to it by the same rule, so they add up to
 * the number printed, a row scaled down to 0 not shown: rows from the rollups (`rollups`), which also hold what ended
 * after as_of, or not yet all the figure found, either way; By status's scan, to the same as_of, only when it comes to
 * more, having found spans that landed after the figure's read. By status's rows from sampled traces (`sampled`), each
 * kept trace standing for several requests, are estimates: on a settled bucket or a live one they're scaled the same
 * way to the figure, less the server's rest row when one shows, which keeps its own count (statusRows passes what's
 * left), a row scaled down to 0 not shown, nor the rest row when its count rounds to 0. By duration's bands (`bands`)
 * are slots, not rows found: every one shows, at 0 too, so the shape stays the same. Otherwise rows that come to more
 * or less were counted apart from the figure: scaling them would make requests up or hide some, so each is rounded as
 * it is. A grey row for what the rows don't reach is only ever the server's, with its reason: the panel never makes
 * one up.
 */
function counted(
  rows: Omit<BreakdownRow, 'count'>[],
  bad: number,
  { live = false, rollups = false, bands = false, sampled = false }: { live?: boolean; rollups?: boolean; bands?: boolean; sampled?: boolean } = {},
): BreakdownRow[] {
  const sum = rows.reduce((total, r) => total + Math.max(0, r.weight), 0)
  const fits = sameCount(sum, bad)
  if (fits || sampled || (live && (rollups || sum > bad))) {
    const counts = apportion(
      rows.map(r => r.weight),
      bad,
    )
    return rows.flatMap((r, i) => {
      const n = counts[i] ?? 0
      return (fits && !sampled) || bands || n > 0 ? [{ ...r, count: formatWhole(n) }] : []
    })
  }
  return rows.map(r => ({ ...r, count: formatWhole(Math.max(0, r.weight)) }))
}

function operationRows(b: SloBreakdown): BreakdownRow[] {
  const ops = b.operations
  const named = (ops?.rows ?? []).filter(r => r.bad > 0).map(r => ({ key: `op:${r.operation}`, label: r.operation, weight: r.bad }))
  const others = ops?.others && ops.others.bad > 0 ? [{ key: 'others', label: otherOperations(ops.others.operations), weight: ops.others.bad, rest: true }] : []
  return counted([...named, ...others], b.figures.bad, { live: b.in_progress, rollups: true })
}

function durationRows(b: SloBreakdown): BreakdownRow[] {
  // Each edge kept with its unit: "300 ms to 1 s"
  const ms = (n: number) => withUnit(formatMs(n))
  // Every band shows, at 0 too, so the shape stays the same
  return counted(
    (b.durations ?? []).map(d => ({
      key: `d:${d.label_from_ms}`,
      label: d.label_to_ms == null ? bandOver(ms(d.label_from_ms)) : bandBetween(ms(d.label_from_ms), ms(d.label_to_ms)),
      weight: d.bad,
    })),
    b.figures.bad,
    { live: b.in_progress, rollups: true, bands: true },
  )
}

function statusRows(page: DrillRequestPage, bad: number, live: boolean): BreakdownRow[] {
  const rows = [...(page.groups?.rows ?? [])]
    .filter(r => r.weight > 0)
    .sort((a, b) => b.weight - a.weight || (a.code ?? Infinity) - (b.code ?? Infinity))
    .map(r => ({ key: `s:${r.scheme}:${r.code}`, label: statusLabel(r.scheme, r.code), weight: r.weight }))
  const rest = page.groups?.unattributed
  // What the list can't cover, under the server's reason, worded as the list's own line words it: the requests before
  // where the list starts, named for what cut it there (the traces kept, or the list's reach), or those with no kept
  // trace. A rest under another reason has no row: its line says something else
  const startsLate = listCut(page.traces).by === 'kept' ? TRACES_EXPIRED_ROW : notListedRow(listStartText(page.traces))
  const label = rest?.reason === 'expired_before' ? startsLate : rest?.reason === 'not_kept' ? NO_TRACE_KEPT_ROW : null
  const restRow = rest && label && rest.weight > 0 ? [{ key: 'rest', label, weight: rest.weight, rest: true }] : []
  if (!page.limited_by.includes('sampled')) return counted([...rows, ...restRow], bad, { live })
  // Sampled traces, which the list's line says: the rows found are scaled to the figure, so By status still adds up to
  // "All 402 errors". The server's rest keeps its own count, and only what's left of the figure is shared out. A rest
  // that rounds to 0 isn't shown, as a row found scaled down to 0 isn't
  const restCount = restRow[0] ? Math.round(restRow[0].weight) : 0
  return [
    ...counted(rows, Math.round(bad) - restCount, { sampled: true }),
    ...(restCount > 0 ? restRow.map(r => ({ ...r, count: formatWhole(restCount) })) : []),
  ]
}

/**
 * Where the bad requests came from: by status code on an operation's SLO, by operation on a service-wide
 * one, by duration band on a latency SLO. The rows add up to the figure. By status comes from the stored
 * traces: with none kept it isn't shown, the list's line saying why, and with too many to count in time one
 * line says so: on a range, to pick a shorter one; on one bucket, to zoom the page to it where that gives
 * shorter buckets.
 */
export function Breakdown({ drill, slo }: { drill: SloDrill; slo: SloInfo }) {
  const { breakdown, groupBy, requests } = drill
  const words = badWords(drill.latency, withUnit(thresholdText(slo)))
  const title = groupBy === 'status' ? BY_STATUS : groupBy === 'operation' ? BY_OPERATION : BY_DURATION
  const tooMany = drill.unit === 'bucket' ? NEEDS_UX_TOO_MANY_TO_SORT_BUCKET(words.noun, drill.zoomsFiner) : tooManyToSort(words.noun)

  if (breakdown.isError) {
    return (
      <DrillSection title={title}>
        <FailedLine onRetry={() => void breakdown.refetch()} />
      </DrillSection>
    )
  }
  const b = breakdown.data
  if (!b) {
    return (
      <DrillSection title={title} busy>
        <PendingLine />
      </DrillSection>
    )
  }
  // Nothing to break down: no requests, or none bad
  if (!(b.figures.total > 0) || !(b.figures.bad > 0)) return null
  const description = allOf(b.figures.bad, words.count(b.figures.bad))

  if (b.group_by === 'operation') {
    return (
      <DrillSection title={BY_OPERATION} description={description}>
        <BreakdownRows label={BY_OPERATION} rows={operationRows(b)} />
      </DrillSection>
    )
  }
  if (b.group_by === 'duration') {
    return (
      <DrillSection title={BY_DURATION} description={description}>
        <BreakdownRows label={BY_DURATION} rows={durationRows(b)} />
      </DrillSection>
    )
  }

  // By status: status codes are only on stored traces
  if (b.traces.expired) return null
  const query = requests.query
  if (query.isError) {
    return (
      <DrillSection title={BY_STATUS}>
        {tooCostly(query.error) ? <EmptyLine>{tooMany}</EmptyLine> : <FailedLine onRetry={() => void query.refetch()} />}
      </DrillSection>
    )
  }
  const page = query.data?.page
  if (!page) {
    return (
      <DrillSection title={BY_STATUS} busy>
        <PendingLine />
      </DrillSection>
    )
  }
  if (page.traces.expired || page.limited_by[0] === 'expired') return null
  // A partial count would read as the whole: one line instead
  if (page.limited_by.includes('uncounted') || page.limited_by.includes('capped')) {
    return (
      <DrillSection title={BY_STATUS}>
        <EmptyLine>{tooMany}</EmptyLine>
      </DrillSection>
    )
  }
  if (!page.groups) return null
  return (
    <DrillSection title={BY_STATUS} description={description}>
      <BreakdownRows label={BY_STATUS} rows={statusRows(page, b.figures.bad, b.in_progress)} />
    </DrillSection>
  )
}
