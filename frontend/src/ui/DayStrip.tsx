import type { CSSProperties } from 'react'
import type { SloStatusCode } from '@/api/client'
import { cn } from '@/lib/utils'
import { STATUS_LABEL } from './status'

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

const FILL: Record<SloStatusCode, string> = {
  healthy: 'bg-ok',
  at_risk: 'bg-warn',
  breached: 'bg-bad',
  warming_up: 'bg-wu',
  no_data: '',
}

/** No requests is hatched, as on the status bar, so it can't be read as healthy. */
const HATCH: CSSProperties = {
  background: 'repeating-linear-gradient(135deg, var(--nodata) 0 2px, var(--hatch) 2px 5px)',
}

/**
 * One small cell per day, in a table cell: when something went wrong over a range,
 * without a chart. Read-only; the status bar is the interactive one. Screen readers
 * hear each day's status in order.
 */
export function DayStrip({ days, label, className }: DayStripProps) {
  const spoken = days.map(d => `${d.label}: ${STATUS_LABEL[d.status]}`).join(', ')
  return (
    <span
      role="img"
      aria-label={`${label}. ${spoken}`}
      className={cn('grid h-4 w-[150px] gap-[2px] print:w-24', className)}
      style={{ gridTemplateColumns: `repeat(${Math.max(days.length, 1)}, minmax(0, 1fr))` }}
    >
      {days.map((d, i) => (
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
