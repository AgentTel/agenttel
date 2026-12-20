import { useLayoutEffect, useRef } from 'react'
import { Link } from 'react-router-dom'
import type { SloInfo } from '@/api/client'
import {
  MAX_REQUESTS,
  REQUEST_PAGE,
  type DrillLimit,
  type DrillRequestPage,
  type DrillSpan,
  type DrillTraces,
} from '@/api/drill'
import { thresholdText } from '@/components/slo/sloText'
import { useShowMoreFocus } from '@/hooks/useShowMoreFocus'
import type { SloDrill } from '@/hooks/useSloDrill'
import { clockText, listCut, listStartText, nothingToList, pinKey } from '@/lib/drill'
import {
  badWords,
  keptFor,
  listReach,
  listStops,
  listStopsBucket,
  noKeptTrace,
  onlySomeKept,
  rowStatus,
  showMore,
  showing,
  statusOk,
  tooManyToList,
  tooManyToListBucket,
  tracesExpired,
  tracesPartlyExpired,
  withUnit,
  type BadWords,
  type SelectionUnit,
} from '@/lib/drillWords'
import { formatMs, formatWhole } from '@/lib/format'
import { cn } from '@/lib/utils'
import { Button } from '@/ui'
import { spansDays } from '@/ui/timeBuckets'
import { tooCostly } from './Breakdown'
import { DrillSection, EmptyLine, FailedLine, LimitLine, PendingLine } from './parts'

/**
 * Why the list starts after the selection's start, at the first minute it reads: the traces the install keeps
 * ("Traces are kept for 7 days, so this list starts at …", the counts covering the whole bucket or range), or how far
 * back one list reaches.
 */
function startsLate(traces: DrillTraces, unit: SelectionUnit): string {
  const from = listStartText(traces)
  const cut = listCut(traces)
  return cut.by === 'kept' ? tracesPartlyExpired(keptFor(cut.days), from, unit) : listReach(cut.days, from)
}

/**
 * What the list can't reach, in its own place under the heading: the first reason, and a line for
 * sampled traces besides. `bad` is how many there are to list. Exhausted or capped counts change nothing here: the list shows what it found.
 */
function limitLines(page: DrillRequestPage, bad: number, words: BadWords, unit: SelectionUnit): string[] {
  const n = formatWhole(bad)
  const line = (reason: DrillLimit | undefined): string | null => {
    switch (reason) {
      case 'expired_before':
        return startsLate(page.traces, unit)
      case 'sampled':
        return onlySomeKept(n)
      case 'not_kept': {
        const missing = Math.round(Math.max(0, bad - (page.stored.weight ?? 0)))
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

/**
 * The failed line in the count's place. It can go without its Try again being pressed: a longer list comes in, and its
 * own read of the figures with it. Focus on Try again then goes to the section's heading, as it does on a press, and
 * nothing scrolls.
 */
function FiguresFailed({ onRetry }: { onRetry: () => void }) {
  const line = useRef<HTMLDivElement>(null)
  // A layout effect, so the line is still in the panel as it goes
  useLayoutEffect(() => {
    const el = line.current
    return () => {
      if (el?.contains(document.activeElement)) el.closest('section')?.querySelector<HTMLElement>('h3')?.focus({ preventScroll: true })
    }
  }, [])
  return (
    <div ref={line} className="mb-1.5">
      <FailedLine onRetry={onRetry} />
    </div>
  )
}

/** A request's own key: a trace can hold several of its operation's spans. */
const rowKey = (span: DrillSpan) => `${span.trace_id}:${span.span_id}`

function RequestRow({ span, latency, wide, dated }: { span: DrillSpan; latency: boolean; wide: boolean; dated: boolean }) {
  // The code By status counts it under, as the server read it: a gRPC code over an HTTP one, so the two agree
  const status = rowStatus(span.scheme, span.code)
  // Red for a request that failed, unless By status calls its status OK: an error whose call said gRPC 0 is grey
  const failed = span.status === 'error' && !statusOk(span.scheme, span.code)
  // On a service-wide SLO the second line starts with the operation; otherwise it's there only for an error
  const detail = [wide ? span.operation : null, span.error].filter(Boolean).join(' · ')
  return (
    <li className="border-t border-line first:border-t-0">
      {/* 4 px each side, taken back by its margins: its words stay where the section's heading starts, and its ring, 2 px
          inside its edges, clears them by 2 px, as the headings' -mx-0.5 px-0.5 does theirs */}
      <Link
        to={`/traces/${encodeURIComponent(span.trace_id)}`}
        className="-mx-1 block px-1 py-[7px] text-[12.5px] text-inherit hover:bg-surface-2 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-[-2px] focus-visible:outline-accent"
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
          <span className={cn('ml-auto tabular-nums text-text', latency && 'font-semibold')}>{withUnit(formatMs(span.duration_ms))}</span>
        </span>{' '}
        {detail && <span className="mt-px block truncate text-text-2">{detail}</span>}
      </Link>
    </li>
  )
}

/**
 * The requests behind the bar, each opening its trace: "Showing 20 of 402 · newest first", the slowest
 * first on a latency SLO. "of 402" is always the figures' count; when the stored traces can't reach all of
 * it, a line says why, and when they reach none of it, that line stands alone under the heading. Where the list counts
 * more than the figures and they couldn't be read again, the panel's failed line, with Try again, takes the count's
 * place, the rows still showing: never "Showing 7 of 6". Show 20 more
 * reads a longer list, up to 100. A list too costly to read, or one that stops at 100, says what shows more: on
 * a range, a shorter one; on one bucket, the page zoomed to it, where that gives shorter buckets.
 */
export function Requests({ drill, slo }: { drill: SloDrill; slo: SloInfo }) {
  const { breakdown, requests, latency, unit } = drill
  const words = badWords(latency, withUnit(thresholdText(slo)))
  // What shows more: a shorter range, or on one bucket, which can't be picked shorter, the page zoomed to it
  const tooMany = unit === 'bucket' ? tooManyToListBucket(words.noun, drill.zoomsFiner) : tooManyToList(words.noun)
  const stops = unit === 'bucket' ? listStopsBucket(MAX_REQUESTS, drill.zoomsFiner) : listStops(MAX_REQUESTS)
  const list = useRef<HTMLUListElement>(null)
  // The list as Show more was pressed: its last row, how many it had, and its section's heading
  const grow = useRef<{ last: string; rows: number; heading: HTMLElement | null } | null>(null)
  const focus = useShowMoreFocus()
  // What the list shows: on a bucket still filling up, a read that counts more than the figures waits as it loads until
  // the figures are read again (useSloDrill), so "of N" is never below the rows shown
  const shown = requests.list
  const page = shown.data?.page
  const spans = page?.spans
  const rows = spans?.length ?? 0

  // Another selection, or the same one on a chart read again, is another list: what was pressed on this one is off
  const selection = pinKey(drill.pin)
  useLayoutEffect(
    () => () => {
      grow.current = null
      focus.drop()
    },
    [selection, focus],
  )
  // Show more moves focus to the first row it added, once the longer list is in (useShowMoreFocus): the row after the
  // one that was last. Not row number `rows`, since requests that came meanwhile move every row down. With that last
  // row gone from the list, that number is the nearest there is. Where the longer list couldn't be read, its rows and the
  // button go, and focus the button had goes to the section's heading, which stays
  useLayoutEffect(() => {
    const from = grow.current
    if (from == null || shown.loadingMore) return
    grow.current = null
    const last = (spans ?? []).findIndex(span => rowKey(span) === from.last)
    const first = last < 0 ? from.rows : last + 1
    focus.land(list.current?.querySelectorAll<HTMLAnchorElement>(':scope > li > a')[first], from.heading)
  }, [spans, shown.loadingMore, focus])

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
  const counted = requests.figuresSay
  if (counted && !(b.figures.total > 0)) return null
  if (counted && !(b.figures.bad > 0)) {
    return (
      <DrillSection title={words.list}>
        <EmptyLine>{words.none(unit)}</EmptyLine>
      </DrillSection>
    )
  }
  if (b.traces.expired || page?.traces.expired) {
    // Only traces deleted leave none of a selection to list (the reach runs back from its end): their days
    return (
      <DrillSection title={words.list}>
        <EmptyLine>{tracesExpired(keptFor(listCut(page?.traces ?? b.traces).days), words.noun)}</EmptyLine>
      </DrillSection>
    )
  }
  const query = requests.query
  if (query.isError) {
    return (
      <DrillSection title={words.list}>
        {tooCostly(query.error) ? <EmptyLine>{tooMany}</EmptyLine> : <FailedLine onRetry={() => void query.refetch()} />}
      </DrillSection>
    )
  }
  if (!page || !shown.data) {
    return (
      <DrillSection title={words.list} busy>
        <PendingLine />
      </DrillSection>
    )
  }

  const loadingMore = shown.loadingMore
  const more = shown.data.hasMore && !loadingMore
  const dated = spansDays(drill.from, drill.to)
  // A service-wide SLO's requests come from many operations, whatever it counts: each row names its own
  const wide = drill.serviceWide
  // With nothing to list, the lines below the heading say why, with no "Showing 0 of …" over them
  const description = nothingToList(page) || !counted ? undefined : showing(formatWhole(rows), formatWhole(b.figures.bad), page.order)
  return (
    <DrillSection title={words.list} description={description} busy={loadingMore || requests.figures === 'reading'}>
      {requests.figures === 'failed' && <FiguresFailed onRetry={requests.retryFigures} />}
      {requests.figures === 'reading' && <PendingLine className="mb-1.5" />}
      {limitLines(page, counted ? b.figures.bad : page.matched, words, unit).map(line => (
        <LimitLine key={line}>{line}</LimitLine>
      ))}
      {rows > 0 && (
        <ul ref={list} role="list">
          {page.spans.map(span => (
            <RequestRow key={rowKey(span)} span={span} latency={latency} wide={wide} dated={dated} />
          ))}
        </ul>
      )}
      {(more || loadingMore) && requests.limit < MAX_REQUESTS ? (
        <div className="mt-2">
          {/* aria-disabled, not disabled, while it loads: a disabled button would drop keyboard focus */}
          <Button
            aria-disabled={loadingMore}
            onClick={e => {
              if (loadingMore) return
              const last = page.spans[rows - 1]
              grow.current = last ? { last: rowKey(last), rows, heading: e.currentTarget.closest('section')?.querySelector('h3') ?? null } : null
              focus.press(e.currentTarget)
              requests.showMore()
            }}
          >
            {showMore(REQUEST_PAGE)}
          </Button>
        </div>
      ) : (
        more && requests.limit >= MAX_REQUESTS && <EmptyLine className="mt-1.5">{stops}</EmptyLine>
      )}
    </DrillSection>
  )
}
