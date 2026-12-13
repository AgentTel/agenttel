import { Children, Fragment, isValidElement, type CSSProperties, type ReactNode } from 'react'
import { cn } from '@/lib/utils'

/**
 * The answer row: status first, then the numbers that apply, each naming
 * its window. One column per cell, two across on a phone; an odd last cell there
 * takes the whole row. The rules between cells are the 1px gaps over the line colour.
 */
export function MetricRow({ children, className }: { children: ReactNode; className?: string }) {
  const cells = countCells(children)
  return (
    <div
      style={{ '--metric-cols': Math.max(cells, 1) } as CSSProperties}
      className={cn(
        'grid grid-cols-2 gap-px overflow-hidden rounded-token border border-line bg-line [&>*]:bg-surface',
        'sm:grid-cols-[repeat(var(--metric-cols),minmax(0,1fr))]',
        'max-sm:[&>*:last-child:nth-child(odd)]:col-span-2',
        className,
      )}
    >
      {children}
    </div>
  )
}

/** The cells the grid lays out: a fragment's children are cells of the row, not one cell. */
function countCells(children: ReactNode): number {
  return Children.toArray(children).reduce<number>(
    (n, child) =>
      n + (isValidElement<{ children?: ReactNode }>(child) && child.type === Fragment ? countCells(child.props.children) : 1),
    0,
  )
}

export interface MetricProps {
  /** Names the window: "SLI, 30-day window", "Burn, last 1 h". */
  label: ReactNode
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
 * A short-history note: grey, not amber, because short history is a fact,
 * not a fault. The full explanation is on hover and focus. `inTabOrder` false
 * leaves it out of the Tab order, as in a table whose rows are Tab stops of
 * their own: the explanation stays on hover and for screen readers.
 */
export function Coverage({ explanation, inTabOrder = true, children }: { explanation: string; inTabOrder?: boolean; children: ReactNode }) {
  return (
    <span
      tabIndex={inTabOrder ? 0 : undefined}
      title={explanation}
      className="cursor-help border-b border-dotted border-text-3 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-0 focus-visible:outline-accent"
    >
      {children}
      <span className="sr-only">. {explanation}</span>
    </span>
  )
}
