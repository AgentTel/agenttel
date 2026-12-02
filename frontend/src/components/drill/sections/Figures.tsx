import type { ReactNode } from 'react'
import type { SloInfo } from '@/api/client'
import { LATENCY_PRECISION, thresholdText } from '@/components/slo/sloText'
import type { SloDrill } from '@/hooks/useSloDrill'
import { clockText, dateText } from '@/lib/drill'
import {
  BURN_CELL,
  SLI_CELL,
  SO_FAR,
  badWords,
  byTimeHeading,
  inThis,
  mostAt,
  mostOn,
  noRequestsIn,
  ofRequests,
  underCell,
  versus,
  withUnit,
} from '@/lib/drillWords'
import { formatBurn, formatObjective, formatSli, formatSloTarget, formatWhole } from '@/lib/format'
import { cn } from '@/lib/utils'
import { Coverage } from '@/ui'
import { clockEnds, dayEnds, spansDays, wholeDays } from '@/ui/timeBuckets'
import { FailedLine, PendingLine } from './parts'

const DAY = 86_400_000

/**
 * One figure: its label, its value and the words under it ("of 539 requests so far"). The words wrap within the cell,
 * a third of a phone's sheet, rather than run past its edge and clip (UX, pass P retake rulings 2).
 */
function Cell({ label, value, detail }: { label: ReactNode; value: string; detail: string }) {
  return (
    <div className="min-w-0 border-l border-line px-3 py-[9px] first:border-l-0 first:pl-4">
      <dt className="text-[11.5px] text-text-3">{label}</dt>
      <dd className="mt-px whitespace-nowrap text-base font-semibold tabular-nums text-text">{value}</dd>
      <dd className="break-words text-[11px] text-text-3">{detail}</dd>
    </div>
  )
}

/**
 * The selection's own figures, so the list's total can be checked against the bar: "Errors 402 of 1,812
 * requests · SLI 77.81% vs 99.50% · Burn 44× in this bucket". A latency SLO's cells are the chart's words,
 * "Over 300 ms" and "Under 300 ms". With no requests, one line says so in their place.
 */
export function Figures({ drill, slo }: { drill: SloDrill; slo: SloInfo }) {
  const { breakdown, unit, latency } = drill
  if (breakdown.isError) {
    return (
      <div className="border-b border-line px-4 py-3">
        <FailedLine onRetry={() => void breakdown.refetch()} />
      </div>
    )
  }
  const b = breakdown.data
  if (!b) {
    return (
      <div aria-busy="true" className="grid grid-cols-3 border-b border-line">
        {[0, 1, 2].map(i => (
          <div key={i} className="border-l border-line px-3 py-[9px] first:border-l-0 first:pl-4">
            <PendingLine className="h-3 w-12" />
            <PendingLine className="mt-1.5 h-5 w-16" />
          </div>
        ))}
      </div>
    )
  }
  if (!(b.figures.total > 0)) {
    return (
      <div className="border-b border-line bg-surface-2 px-4 py-3">
        <p className="text-[12.5px] text-text-2">{noRequestsIn(unit)}</p>
      </div>
    )
  }
  const threshold = withUnit(thresholdText(slo))
  const words = badWords(latency, threshold)
  const target = latency ? formatObjective(slo.objective) : formatSloTarget('availability', slo.target)
  return (
    <dl className="grid grid-cols-3 border-b border-line">
      <Cell
        label={latency ? <Coverage explanation={LATENCY_PRECISION}>{words.cell}</Coverage> : words.cell}
        value={formatWhole(b.figures.bad)}
        detail={ofRequests(b.figures.total, b.in_progress)}
      />
      {/* From its counts, rounded once, as the SLO page's SLI is (formatSli) */}
      <Cell label={latency ? underCell(threshold) : SLI_CELL} value={formatSli(b.figures)} detail={versus(target)} />
      <Cell label={BURN_CELL} value={formatBurn(b.figures.burn_rate)} detail={b.in_progress ? SO_FAR : inThis(unit)} />
    </dl>
  )
}

/**
 * The selection a step finer, as grey bars like the chart's line: "By minute · most at 14:37: 30 errors".
 * Hidden with nothing bad in it, or when the selection is already the smallest step. Bars regrouped from a
 * long drag's start end with a shorter one, drawn narrower. A bar with no requests is a gap, as the chart's
 * line has one: nothing drawn in its place. The bars are for the eye only: what reads out is the heading,
 * the busiest bar and the ends. With another bar as busy as the busiest, by the whole count the line would
 * print, there's no one bar to name, and no "most at" line.
 */
export function ByTime({ drill, slo }: { drill: SloDrill; slo: SloInfo }) {
  const b = drill.breakdown.data
  const bars = b?.by_time.bars ?? []
  if (!b || !(b.figures.total > 0) || !(b.figures.bad > 0) || bars.length < 2) return null
  const words = badWords(drill.latency, withUnit(thresholdText(slo)))
  const barMs = b.by_time.bar_seconds * 1000
  const lastBar = bars[bars.length - 1] as (typeof bars)[number]
  const first = Date.parse((bars[0] as (typeof bars)[number]).start)
  const last = Date.parse(lastBar.end)
  const max = Math.max(...bars.map(bar => bar.bad))
  const top = bars.find(bar => bar.bad === max) ?? bars[0]
  const topAt = Date.parse((top as (typeof bars)[number]).start)
  const count = words.count(max)
  const days = barMs >= DAY
  // Where a bar ends as it's named: on a selection still filling up, the last one is cut at the chart's as_of, but is
  // named as the bar it fills, up to the selection's own end, as the header names a bucket still filling up
  const ownEnd = (bar: (typeof bars)[number]) =>
    b.in_progress && bar === lastBar ? Math.min(Date.parse(bar.start) + barMs, drill.to) : Date.parse(bar.end)
  // A bar of a day or more is named by its days when it runs from a local midnight to one: "most on 7 Nov",
  // "most on 6 – 7 Nov". Otherwise it's named by its start, as a shorter bar is, "most at 6 Nov 05:30": its days are
  // UTC's, or start where a long drag does, so its ends often aren't midnights
  const topDays = days ? wholeDays(topAt, ownEnd(top as (typeof bars)[number])) : null
  const tied = bars.filter(bar => Math.round(bar.bad) === Math.round(max)).length > 1
  const most = tied ? null : topDays ? mostOn(topDays, count) : mostAt(clockText(topAt, { withDate: spansDays(first, last) }), count)
  // The two ends by their days where the bars run from a local midnight to one, as they're named, so the right one is
  // the last day, not the midnight after it (dayEnds): "14 Aug" and "11 Nov" for a range to 12 Nov 00:00. By their
  // times otherwise, as the strip's ends always were (Run S, 3 and 4): a day By hour from midnight reads "00:00" and
  // "00:00" under its bars, where a section's span of 24 h or more by the clock, or covering a whole local day, names its
  // dates (spanEnds)
  const stripDays = days ? dayEnds(first, ownEnd(lastBar)) : null
  const [startText, endText] = stripDays ? [dateText(stripDays[0]), dateText(stripDays[1])] : clockEnds(first, last, 'HH:mm', { clockOnly: true })
  // A bar width with no approved words leaves its place empty, the busiest bar still on the right
  const heading = byTimeHeading(b.by_time.bar_seconds)

  return (
    <div className="border-b border-line px-4 pb-3 pt-2.5">
      <p className="flex justify-between gap-3 text-[11.5px] text-text-3">
        <span>{heading}</span>{' '}
        <span className="text-right tabular-nums">{most}</span>
      </p>
      <div aria-hidden="true" className="mb-0.5 mt-1 flex h-[34px] items-end gap-0.5">
        {bars.map(bar => {
          const width = (Date.parse(bar.end) - Date.parse(bar.start)) / barMs
          // A bar with no requests is a gap, drawn as one: its place kept, with nothing in it
          const gap = !(bar.total > 0)
          return (
            <i
              key={bar.start}
              data-bar=""
              data-gap={gap ? '' : undefined}
              // At least 3:1 against the panel in both themes, as a bar must be; one with requests and nothing bad is a
              // zero dash in the no-data grey. Forced colours would draw both in the panel's own colour, so there they
              // take the system's: CanvasText, and GrayText for the zero dash (UX, retake10 rulings 3b)
              className={cn(
                'min-h-px rounded-[1px]',
                gap ? null : bar.bad > 0 ? 'bg-text-3 opacity-80 forced-colors:bg-[CanvasText]' : 'bg-nodata forced-colors:bg-[GrayText]',
              )}
              style={{ flexGrow: width > 0 ? width : 1, flexShrink: 1, flexBasis: '0%', height: `${Math.max(4, (bar.bad / max) * 100)}%` }}
            />
          )
        })}
      </div>
      <p className="flex justify-between text-[11.5px] tabular-nums text-text-3">
        <span>{startText}</span>{' '}
        <span>{endText}</span>
      </p>
    </div>
  )
}
