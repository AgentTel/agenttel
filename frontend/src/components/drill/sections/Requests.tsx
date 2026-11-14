import { useLayoutEffect, useRef } from 'react'
import { Link } from 'react-router-dom'
import type { SloInfo } from '@/api/client'
import { MAX_REQUESTS, REQUEST_PAGE, type DrillLimit, type DrillRequestPage, type DrillSpan, type SloBreakdown } from '@/api/drill'
import { thresholdText } from '@/components/slo/sloText'
import type { SloDrill } from '@/hooks/useSloDrill'
import { clockText } from '@/lib/drill'
import {
  NEEDS_UX_GRPC_ROW,
  badWords,
  keptFor,
  listStops,
  noKeptTrace,
  onlySomeKept,
  showMore,
  showing,
  tooManyToList,
  tracesExpired,
  tracesPartlyExpired,
  type BadWords,
} from '@/lib/drillWords'
import { formatMs, formatWhole } from '@/lib/format'
import { cn } from '@/lib/utils'
import { Button } from '@/ui'
import { spansDays } from '@/ui/timeBuckets'
import { tooCostly } from './Breakdown'
import { DrillSection, EmptyLine, FailedLine, LimitLine, PendingLine } from './parts'

/** The days the install keeps traces, for its lines; 7 where it doesn't say. */
const keptDays = (b: Pick<SloBreakdown, 'traces'>) => keptFor(b.traces.kept_days ?? 7)

/**
 * What the list can't reach, in its own place under the heading: the first reason, and a line for
 * sampled traces besides. Exhausted or capped counts change nothing here: the list shows what it found.
 */
function limitLines(page: DrillRequestPage, b: SloBreakdown, words: BadWords): string[] {
  const n = formatWhole(b.figures.bad)
  const line = (reason: DrillLimit | undefined): string | null => {
    switch (reason) {
      case 'expired_before':
        return tracesPartlyExpired(keptDays(b), clockText(Date.parse(page.traces.held_from), { withDate: true }))
      case 'sampled':
        return onlySomeKept(n)
      case 'not_kept': {
        const missing = Math.round(Math.max(0, b.figures.bad - (page.stored.weight ?? 0)))
        return missing > 0 ? noKeptTrace(missing, formatWhole(missing), words.noun) : null
      }
      default:
        return null
    }
  }
  const first = page.limited_by[0]
  const lines = [line(first)]
  if (first !== 'sampled' && page.limited_by.includes('sampled')) lines.push(line('sampled'))
  return lines.filter((l): l is string => l != null)
}

function RequestRow({ span, latency, wide, dated }: { span: DrillSpan; latency: boolean; wide: boolean; dated: boolean }) {
  const failed = span.status === 'error'
  const status = span.http_status != null ? String(span.http_status) : span.grpc_status != null ? NEEDS_UX_GRPC_ROW(span.grpc_status) : null
  // On a service-wide SLO the second line starts with the operation; otherwise it's there only for an error
  const detail = [wide ? span.operation : null, span.error].filter(Boolean).join(' · ')
  return (
    <li className="border-t border-line first:border-t-0">
      <Link
        to={`/traces/${encodeURIComponent(span.trace_id)}`}
        className="block py-[7px] text-[12.5px] text-inherit hover:bg-surface-2 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-[-2px] focus-visible:outline-accent"
      >
        <span className="flex items-baseline gap-2.5">
          {/* The spaces keep the parts apart when the row is read out; in a flex row they take no room */}
          <span className="font-mono text-[11.5px] tabular-nums text-text-3">
            {clockText(Date.parse(span.end_time), { seconds: true, withDate: dated })}
          </span>{' '}
          {status && (
            <>
              <span className={cn('tabular-nums', failed ? 'font-semibold text-bad-text' : 'font-medium text-text-2')}>{status}</span>{' '}
            </>
          )}
          <span className={cn('ml-auto tabular-nums text-text', latency && 'font-semibold')}>{formatMs(span.duration_ms)}</span>
        </span>{' '}
        {detail && <span className="mt-px block truncate text-text-2">{detail}</span>}
      </Link>
    </li>
  )
}

/**
 * The requests behind the bar, each opening its trace: "Showing 20 of 402 · newest first", the slowest
 * first on a latency SLO. "of 402" is always the figures' count; when the stored traces can't reach all of
 * it, a line says why. Show 20 more reads a longer list, up to 100.
 */
export function Requests({ drill, slo }: { drill: SloDrill; slo: SloInfo }) {
  const { breakdown, requests, latency, unit } = drill
  const words = badWords(latency, thresholdText(slo))
  const list = useRef<HTMLUListElement>(null)
  const grow = useRef<number | null>(null)
  const page = requests.query.data?.page
  const rows = page?.spans.length ?? 0

  // Show more moves focus to the first row it added, once the longer list is in
  useLayoutEffect(() => {
    const from = grow.current
    if (from == null || requests.query.isPlaceholderData) return
    grow.current = null
    if (rows > from) list.current?.querySelectorAll<HTMLAnchorElement>(':scope > li > a')[from]?.focus()
  }, [rows, requests.query.isPlaceholderData])

  if (breakdown.isError) {
    return (
      <DrillSection title={words.list}>
        <FailedLine
          onRetry={() => {
            void breakdown.refetch()
            if (requests.query.isError) void requests.query.refetch()
          }}
        />
      </DrillSection>
    )
  }
  const b = breakdown.data
  if (!b) {
    return (
      <DrillSection title={words.list} busy>
        <PendingLine />
      </DrillSection>
    )
  }
  if (!(b.figures.total > 0)) return null
  if (!(b.figures.bad > 0)) {
    return (
      <DrillSection title={words.list}>
        <EmptyLine>{words.none(unit)}</EmptyLine>
      </DrillSection>
    )
  }
  if (b.traces.expired || page?.traces.expired) {
    return (
      <DrillSection title={words.list}>
        <EmptyLine>{tracesExpired(keptDays(b), words.noun)}</EmptyLine>
      </DrillSection>
    )
  }
  const query = requests.query
  if (query.isError) {
    return (
      <DrillSection title={words.list}>
        {tooCostly(query.error) ? <EmptyLine>{tooManyToList(words.noun)}</EmptyLine> : <FailedLine onRetry={() => void query.refetch()} />}
      </DrillSection>
    )
  }
  if (!page || !query.data) {
    return (
      <DrillSection title={words.list} busy>
        <PendingLine />
      </DrillSection>
    )
  }

  const loadingMore = query.isPlaceholderData
  const more = query.data.hasMore && !loadingMore
  const dated = spansDays(drill.from, drill.to)
  // Its requests come from many operations when the breakdown is by operation: each row names its own
  const wide = b.group_by === 'operation'
  return (
    <DrillSection title={words.list} description={showing(formatWhole(rows), formatWhole(b.figures.bad), page.order)} busy={loadingMore}>
      {limitLines(page, b, words).map(line => (
        <LimitLine key={line}>{line}</LimitLine>
      ))}
      {rows > 0 && (
        <ul ref={list} role="list">
          {page.spans.map(span => (
            <RequestRow key={`${span.trace_id}:${span.span_id}`} span={span} latency={latency} wide={wide} dated={dated} />
          ))}
        </ul>
      )}
      {(more || loadingMore) && requests.limit < MAX_REQUESTS ? (
        <div className="mt-2">
          {/* aria-disabled, not disabled, while it loads: a disabled button would drop keyboard focus */}
          <Button
            aria-disabled={loadingMore}
            onClick={() => {
              if (loadingMore) return
              grow.current = rows
              requests.showMore()
            }}
            className="aria-disabled:cursor-not-allowed aria-disabled:opacity-[.45] aria-disabled:hover:bg-surface"
          >
            {showMore(REQUEST_PAGE)}
          </Button>
        </div>
      ) : (
        more && requests.limit >= MAX_REQUESTS && <EmptyLine className="mt-1.5">{listStops(MAX_REQUESTS)}</EmptyLine>
      )}
    </DrillSection>
  )
}
