import { ResponseError, type SloInfo } from '@/api/client'
import type { DrillRequestPage, SloBreakdown } from '@/api/drill'
import { thresholdText } from '@/components/slo/sloText'
import type { SloDrill } from '@/hooks/useSloDrill'
import { apportion, listCut, listStartText, sameCount } from '@/lib/drill'
import {
  BY_DURATION,
  BY_OPERATION,
  BY_STATUS,
  NEEDS_UX_NOT_LISTED_ROW,
  NO_TRACE_KEPT_ROW,
  TRACES_EXPIRED_ROW,
  allOf,
  badWords,
  bandBetween,
  bandOver,
  otherOperations,
  statusLabel,
  tooManyToSort,
} from '@/lib/drillWords'
import { formatMs, formatWhole } from '@/lib/format'
import { BreakdownRows, DrillSection, EmptyLine, FailedLine, PendingLine, type BreakdownRow } from './parts'

/** A read refused as too costly for its range: the envelope's own error, not a route's refusal. */
export function tooCostly(error: unknown): boolean {
  return error instanceof ResponseError && error.status === 422 && typeof error.body?.error === 'string'
}

/**
 * Rows in whole numbers. When the rows come to the figure they're of (sampled weights are fractional), their
 * counts add up to it, the largest remainders rounding up. On a bucket still filling up (`live`), By status's
 * scan can find spans the figure's read hadn't counted yet: rows that come to more are scaled to the figure by
 * the same rule, so they add up to the number printed, and a row scaled down to 0 isn't shown, since the figure
 * hasn't counted its requests yet. Otherwise rows that come to more or less were counted apart from the figure:
 * scaling them would make requests up or hide some, so each is rounded as it is, and what they don't reach of the
 * figure is a grey row named `rest`, when the breakdown has a name for it.
 */
function counted(rows: Omit<BreakdownRow, 'count'>[], bad: number, { rest, live = false }: { rest?: string; live?: boolean } = {}): BreakdownRow[] {
  const sum = rows.reduce((total, r) => total + Math.max(0, r.weight), 0)
  const fits = sameCount(sum, bad)
  if (fits || (live && sum > bad)) {
    const counts = apportion(
      rows.map(r => r.weight),
      bad,
    )
    return rows.flatMap((r, i) => {
      const n = counts[i] ?? 0
      return fits || n > 0 ? [{ ...r, count: formatWhole(n) }] : []
    })
  }
  const own = rows.map(r => ({ ...r, count: formatWhole(Math.max(0, r.weight)) }))
  const short = Math.round(bad) - own.reduce((total, r) => total + Math.round(Math.max(0, r.weight)), 0)
  return rest && short > 0 ? [...own, { key: 'short', label: rest, weight: short, count: formatWhole(short), rest: true }] : own
}

function operationRows(b: SloBreakdown): BreakdownRow[] {
  const ops = b.operations
  const named = (ops?.rows ?? []).filter(r => r.bad > 0).map(r => ({ key: `op:${r.operation}`, label: r.operation, weight: r.bad }))
  const others = ops?.others && ops.others.bad > 0 ? [{ key: 'others', label: otherOperations(ops.others.operations), weight: ops.others.bad, rest: true }] : []
  return counted([...named, ...others], b.figures.bad)
}

function durationRows(b: SloBreakdown): BreakdownRow[] {
  // Every band shows, at 0 too, so the shape stays the same
  return counted(
    (b.durations ?? []).map(d => ({
      key: `d:${d.label_from_ms}`,
      label: d.label_to_ms == null ? bandOver(formatMs(d.label_from_ms)) : bandBetween(formatMs(d.label_from_ms), formatMs(d.label_to_ms)),
      weight: d.bad,
    })),
    b.figures.bad,
  )
}

function statusRows(page: DrillRequestPage, bad: number, live: boolean): BreakdownRow[] {
  const rows = [...(page.groups?.rows ?? [])]
    .filter(r => r.weight > 0)
    .sort((a, b) => b.weight - a.weight || (a.code ?? Infinity) - (b.code ?? Infinity))
    .map(r => ({ key: `s:${r.scheme}:${r.code}`, label: statusLabel(r.scheme, r.code), weight: r.weight }))
  const rest = page.groups?.unattributed
  // The requests before where the list starts are named for what cut it there: the traces kept, or the list's
  // reach, by the list's start as its line has it
  const startsLate = listCut(page.traces).by === 'kept' ? TRACES_EXPIRED_ROW : NEEDS_UX_NOT_LISTED_ROW(listStartText(page.traces))
  const restRow =
    rest && rest.weight > 0
      ? [{ key: 'rest', label: rest.reason === 'expired_before' ? startsLate : NO_TRACE_KEPT_ROW, weight: rest.weight, rest: true }]
      : []
  // Requests the scan didn't find, with no remainder of the server's to say why, have no trace kept (yet)
  return counted([...rows, ...restRow], bad, { rest: restRow.length ? undefined : NO_TRACE_KEPT_ROW, live })
}

/**
 * Where the bad requests came from: by status code on an operation's SLO, by operation on a service-wide
 * one, by duration band on a latency SLO. The rows add up to the figure. By status comes from the stored
 * traces: with none kept it isn't shown, the list's line saying why, and with too many to count in time one
 * line says so.
 */
export function Breakdown({ drill, slo }: { drill: SloDrill; slo: SloInfo }) {
  const { breakdown, groupBy, requests } = drill
  const words = badWords(drill.latency, thresholdText(slo))
  const title = groupBy === 'status' ? BY_STATUS : groupBy === 'operation' ? BY_OPERATION : BY_DURATION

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
  const description = allOf(words.count(b.figures.bad))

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
        {tooCostly(query.error) ? <EmptyLine>{tooManyToSort(words.noun)}</EmptyLine> : <FailedLine onRetry={() => void query.refetch()} />}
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
        <EmptyLine>{tooManyToSort(words.noun)}</EmptyLine>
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
