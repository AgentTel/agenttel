import type { SloStatusCode } from '@/api/client'
import { coverageSpanShort, formatBudgetLeft, formatCoverage } from '@/lib/format'
import { cn } from '@/lib/utils'
import { Coverage } from './MetricRow'

export interface BudgetCellProps {
  /** The SLO's status, from the API (budget_status). */
  status: SloStatusCode
  /** Budget left as the API serves it, 0–1. */
  remaining: number | null | undefined
  windowDays: number
  /** While warming up: hours of history so far, of the 24 it takes. */
  warmingUpHours?: number | null
  /** Why there's no budget, when it isn't that nothing called it. */
  noDataText?: string
  /** Where the budget's history starts (`budget_covered_from`): a shorter span than the window is said. */
  coveredFrom?: string | null
  /** The time the span is measured to; now by default. */
  now?: Date
  /**
   * Whether the span is a Tab stop, for its explanation on focus; true by default. The SLOs list, the service
   * page and the report pass false: their rows keep the Tab stops they had, and the explanation stays on hover
   * and for screen readers.
   */
  spanInTabOrder?: boolean
  className?: string
}

const TONE: Record<SloStatusCode, { fill: string; value: string }> = {
  healthy: { fill: 'bg-ok', value: 'text-ok-text' },
  at_risk: { fill: 'bg-warn', value: 'text-warn-text' },
  breached: { fill: 'bg-bad', value: 'text-bad-text' },
  stale: { fill: 'bg-nodata', value: 'text-text-3' },
  warming_up: { fill: 'bg-wu', value: 'text-text' },
  no_data: { fill: '', value: 'text-text-3' },
}

/**
 * The same budget cell on every screen: a bar, the share left and its window.
 * "No data" never shows a full budget: the bar is hatched instead. A budget whose
 * history is shorter than its window says the span it covers, in short units
 * ("measured over 1.1 of 30 d"), with the SLO page's explanation on hover and focus.
 */
export function BudgetCell({
  status, remaining, windowDays, warmingUpHours, noDataText, coveredFrom, now, spanInTabOrder = true, className,
}: BudgetCellProps) {
  const noData = status === 'no_data' || remaining == null
  const tone = TONE[noData ? 'no_data' : status]
  const width = noData ? 0 : Math.max(0, Math.min(1, remaining)) * 100
  // A warming-up budget says its hours instead. The span and its explanation are read at one moment, so they agree
  const at = now ?? new Date()
  const measured = !noData && status !== 'warming_up' ? coverageSpanShort(coveredFrom, windowDays, at) : null
  const explanation = measured ? formatCoverage(coveredFrom, windowDays, at)?.explanation : undefined

  let window = measured ? '' : `of ${windowDays} d`
  if (noData) window = noDataText ?? 'no requests in the window'
  else if (status === 'warming_up') {
    window = warmingUpHours != null ? `warming up · ${Math.floor(warmingUpHours)} of 24 h` : 'warming up'
  } else if (status === 'at_risk') window += ' · at risk'
  else if (status === 'breached') window += ' · breached'

  return (
    // In a narrow card the window drops to its own line rather than being cut: it says "at risk" in words
    <span className={cn('inline-flex min-w-0 flex-wrap items-center gap-x-2 gap-y-0.5', className)}>
      <span
        aria-hidden="true"
        className="h-1.5 w-16 flex-none overflow-hidden rounded-[3px] bg-surface-2 shadow-[inset_0_0_0_1px_var(--line)]"
        style={
          noData
            ? { background: 'repeating-linear-gradient(135deg, var(--hatch) 0 4px, var(--surface) 4px 8px)' }
            : undefined
        }
      >
        {!noData && <span className={cn('block h-full rounded-[3px]', tone.fill)} style={{ width: `${width}%` }} />}
      </span>
      <span className={cn('tabular-nums', noData ? 'font-medium' : 'font-semibold', tone.value)}>
        {noData ? 'No data' : formatBudgetLeft(remaining)}
      </span>
      <span className="whitespace-nowrap text-xs text-text-3">
        {measured && explanation ? (
          <>
            <Coverage explanation={explanation} inTabOrder={spanInTabOrder}>{`measured over ${measured}`}</Coverage>
            {window}
          </>
        ) : (
          window
        )}
      </span>
    </span>
  )
}
