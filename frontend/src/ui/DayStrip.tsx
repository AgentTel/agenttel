import type { CSSProperties } from 'react'
import type { SloStatusCode } from '@/api/client'
import { cn } from '@/lib/utils'
import { STATUS_LABEL, worstStatus } from './status'

export interface DayStripDay {
  /** The day, as the caller names it: "20 Oct". */
  label: string
  status: SloStatusCode
}

export interface DayStripProps {
  days: readonly DayStripDay[]
  /** What the strip is of, for screen readers: "checkout · POST /payments, each day". */
  label: string
  className?: string
}

/** Past a month the strip shows weeks: 90 days of 1-px cells would read as nothing. */
const WEEKLY_PAST = 31

const FILL: Record<SloStatusCode, string> = {
  healthy: 'bg-ok',
  at_risk: 'bg-warn',
  breached: 'bg-bad',
  stale: '',
  warming_up: 'bg-wu',
  no_data: '',
}

/** No requests is hatched, as on the status bar, so it can't be read as healthy. */
const HATCH: CSSProperties = {
  background: 'repeating-linear-gradient(135deg, var(--nodata) 0 2px, var(--hatch) 2px 5px)',
}

/** Seven days to a cell, each the worst status of its days, named by its first and last day. */
function byWeek(days: readonly DayStripDay[]): DayStripDay[] {
  const weeks: DayStripDay[] = []
  for (let i = 0; i < days.length; i += 7) {
    const week = days.slice(i, i + 7)
    const first = week[0]!
    const last = week[week.length - 1]!
    weeks.push({
      label: week.length > 1 ? `${first.label} – ${last.label}` : first.label,
      status: worstStatus(week.map(d => d.status)) as SloStatusCode,
    })
  }
  return weeks
}

/**
 * One small cell per day, in a table cell: when something went wrong over a range,
 * without a chart. Past a month, one cell per week. No cell is narrower than about
 * 3 px, on screen or in print. Read-only; the status bar is the interactive one.
 */
export function DayStrip({ days, label, className }: DayStripProps) {
  const weekly = days.length > WEEKLY_PAST
  const cells = weekly ? byWeek(days) : days
  const spoken = cells.map(d => `${d.label}: ${STATUS_LABEL[d.status]}`).join(', ')
  return (
    <span
      role="img"
      aria-label={`${label}${weekly ? ', week by week' : ''}. ${spoken}`}
      className={cn(
        'grid h-4 w-[150px] print:w-[120px]',
        // 31 cells at 150 px: 1-px gaps; in print, none
        cells.length <= 15 ? 'gap-[2px]' : 'gap-px print:gap-0',
        className,
      )}
      style={{ gridTemplateColumns: `repeat(${Math.max(cells.length, 1)}, minmax(0, 1fr))` }}
    >
      {cells.map((d, i) => (
        <i
          key={i}
          title={`${d.label}: ${STATUS_LABEL[d.status]}`}
          className={cn('rounded-[2px]', FILL[d.status])}
          style={d.status === 'no_data' ? HATCH : undefined}
        />
      ))}
    </span>
  )
}
