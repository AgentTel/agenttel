import type { ReactNode } from 'react'
import { cn } from '@/lib/utils'

/**
 * The answer row (mock 3): status first, then up to three numbers, each naming
 * its window. Four across, two across on a phone.
 */
export function MetricRow({ children, className }: { children: ReactNode; className?: string }) {
  return (
    <div
      className={cn(
        'grid grid-cols-2 overflow-hidden rounded-token border border-line bg-surface sm:grid-cols-4',
        // Inner rules between cells, whichever way the grid wraps
        '[&>*]:border-line max-sm:[&>*:nth-child(odd)]:border-r max-sm:[&>*:nth-child(-n+2)]:border-b sm:[&>*:not(:last-child)]:border-r',
        className,
      )}
    >
      {children}
    </div>
  )
}

export interface MetricProps {
  /** Names the window: "SLI, 30-day window", "Burn, last 1 h". */
  label: string
  /** The number, or a StatusPill for the status cell. */
  value: ReactNode
  /** A smaller comparison after the value: "vs 97.89%". */
  compare?: ReactNode
  /** Colour the value by status; only for budget and status values. */
  tone?: 'ok' | 'warn' | 'bad'
  /** One line under the value. */
  detail?: ReactNode
}

const TONE = { ok: 'text-ok-text', warn: 'text-warn-text', bad: 'text-bad-text' }

export function Metric({ label, value, compare, tone, detail }: MetricProps) {
  const isText = typeof value === 'string' || typeof value === 'number'
  return (
    <div className="min-w-0 px-4 py-3.5">
      <div className="text-xs text-text-3">{label}</div>
      {isText ? (
        // The comparison wraps under the value on a narrow cell; the value itself is never cut
        <div className="my-1 flex flex-wrap items-baseline gap-x-1.5">
          <span
            className={cn(
              'text-[28px] font-semibold leading-[1.2] tracking-[-0.02em] tabular-nums',
              tone ? TONE[tone] : 'text-text',
            )}
          >
            {value}
          </span>
          {compare && <small className="text-sm font-medium tabular-nums text-text-3">{compare}</small>}
        </div>
      ) : (
        <div className="mb-1.5 mt-2">{value}</div>
      )}
      {detail && <div className="text-xs text-text-2">{detail}</div>}
    </div>
  )
}

/**
 * A short-history note (Q-COV): grey, not amber, because short history is a
 * fact, not a fault. The full explanation is on hover and focus.
 */
export function Coverage({ explanation, children }: { explanation: string; children: ReactNode }) {
  return (
    <span
      tabIndex={0}
      title={explanation}
      className="cursor-help border-b border-dotted border-text-3 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent"
    >
      {children}
      <span className="sr-only">. {explanation}</span>
    </span>
  )
}
