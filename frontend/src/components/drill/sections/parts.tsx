import { useLayoutEffect, useRef, type MouseEvent, type ReactNode } from 'react'
import { NOT_LOADED, TRY_AGAIN } from '@/lib/drillWords'
import { cn } from '@/lib/utils'
import { clickedBy, focusBack, type ClosedBy } from '../DrillPanel'

/**
 * The pieces every section of a drill-down panel is built from. A section keeps its heading whatever it
 * has to show, so the panel's shape never changes: rows, one line when it has none, or the line that
 * says it failed, with Try again, in its own place.
 */

/**
 * A section's heading, which takes focus from Try again (FailedLine), outside the Tab order: the ring after a key, and
 * Tailwind's focus:outline-none otherwise, which forced colours draw while it has focus, and nothing while it hasn't (UX,
 * R9 answers 3)
 */
const SECTION_HEADING = cn(
  '-mx-0.5 rounded-token-sm px-0.5 text-[13px] font-semibold text-text focus:outline-none',
  'focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-0 focus-visible:outline-accent',
)

/** The section headings Try again put focus on, and how it was pressed: a key, or a pointer (FailedLine). */
const retried = new WeakMap<HTMLElement, ClosedBy>()

/**
 * A section: its heading, the span it covers, then what it found. Unnamed, so it isn't a landmark of its own
 * inside the panel's: its heading gives the panel its shape. After Try again it shows what a first load would, its
 * usual line when it has nothing to list ("No deploys from …"), its heading keeping focus. Where a first load would show
 * no section at all (By status with nothing bad, the list with no requests), it goes as it would have, and focus, on
 * its heading from Try again, goes to the panel's heading, the ring as Try again was pressed, never to nothing (UX, R6
 * answers).
 */
export function DrillSection({
  title,
  description,
  busy,
  children,
}: {
  title: string
  description?: ReactNode
  busy?: boolean
  children: ReactNode
}) {
  const heading = useRef<HTMLHeadingElement>(null)
  // A layout effect, so the section is still in the panel as it goes: focus on its heading, put there by Try again,
  // goes to the panel's own. Nothing else that goes with focus there moves it: the panel itself going sends it on first
  useLayoutEffect(() => {
    const el = heading.current
    return () => {
      const by = el && retried.get(el)
      if (!el || by == null || el !== document.activeElement) return
      focusBack(el.closest('aside, [role="dialog"]')?.querySelector<HTMLElement>('h2') ?? null, by)
    }
  }, [])
  return (
    <section aria-busy={busy || undefined} className="border-b border-line px-4 py-3 last:border-b-0">
      {/* Try again puts focus here, the section's place while it reads again: its ring as the panel's heading has it */}
      <h3 ref={heading} tabIndex={-1} className={SECTION_HEADING}>
        {title}
      </h3>
      {description && <p className="mb-1.5 text-xs text-text-3">{description}</p>}
      {children}
    </section>
  )
}

/** A section that has nothing to show: one line. */
export function EmptyLine({ children, className }: { children: ReactNode; className?: string }) {
  return <p className={cn('text-[12.5px] text-text-3', className)}>{children}</p>
}

/** A note in a section's own place: what a list can't reach, and why. */
export function LimitLine({ children }: { children: ReactNode }) {
  return <p className="mb-2 mt-0.5 rounded-[7px] bg-surface-2 px-[9px] py-[7px] text-[12.5px] text-text-2">{children}</p>
}

/**
 * Where focus goes from Try again, which goes as its section reads again: that section's heading, or, for the figures,
 * which have none, the panel's. Either stays as the read comes in or fails again.
 */
function headingFor(button: HTMLElement): HTMLElement | null {
  const panel = button.closest<HTMLElement>('aside, [role="dialog"]')
  const section = button.closest('section')
  if (section && (panel == null || panel.contains(section))) return section.querySelector<HTMLElement>('h3')
  return panel?.querySelector<HTMLElement>('h2') ?? null
}

/**
 * A section that failed: "Couldn't load this. Try again", the others still showing. Try again puts focus on that
 * section's heading, with the ring only when it was pressed by a key (UX, pass P retake rulings 10), and the section reads
 * again: the button goes, the heading stays, and nothing moves focus again as the read ends, unless the section goes
 * with it, where a first load would show none (DrillSection).
 */
export function FailedLine({ onRetry }: { onRetry: () => void }) {
  const retry = (e: MouseEvent<HTMLButtonElement>) => {
    const heading = headingFor(e.currentTarget)
    const by = clickedBy(e)
    focusBack(heading, by)
    if (heading?.tagName === 'H3') retried.set(heading, by)
    onRetry()
  }
  return (
    <p className="text-[12.5px] text-text-2">
      {NOT_LOADED}{' '}
      <button
        type="button"
        onClick={retry}
        className="font-medium text-accent-text hover:underline focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent"
      >
        {TRY_AGAIN}
      </button>
    </p>
  )
}

/** A line's place while it loads. */
export function PendingLine({ className }: { className?: string }) {
  return <div aria-hidden="true" className={cn('h-4 w-2/3 animate-pulse rounded-token-sm bg-surface-2', className)} />
}

/**
 * A timed list: its rows' times in one column, as wide as the widest time in it, so every row's words start at one x.
 * That's 44 px for times of day ("14:30"), and wider when the rows carry their dates ("10 Nov 22:04" beside
 * "8 Nov 14:34"): each row's own time would start its words at its own x.
 */
export function TimedList({ children }: { children: ReactNode }) {
  return (
    // role="list": Safari drops a list's semantics once its bullets are styled away
    <ul role="list" className="grid grid-cols-[max-content_minmax(0,1fr)] gap-x-2.5">
      {children}
    </ul>
  )
}

/** One row of a timed list (TimedList): its time, then what happened, in the list's two columns. */
export function TimedRow({ time, dateTime, children }: { time: string; dateTime: string; children: ReactNode }) {
  return (
    <li className="col-span-2 grid grid-cols-subgrid border-t border-line py-1.5 text-[12.5px] first:border-t-0">
      <time dateTime={dateTime} className="min-w-[44px] tabular-nums text-text-3">
        {time}
      </time>{' '}
      {/* The space keeps the time apart from what follows when read out; in a grid it takes no room */}
      <span className="min-w-0 break-words text-text-2">{children}</span>
    </li>
  )
}

export interface BreakdownRow {
  key: string
  label: string
  /** What its bar is drawn from: its share of the whole. */
  weight: number
  /** The whole number shown: the rows add up to the figure they're of. */
  count: string
  /** A remainder the stored traces can't attribute: grey, and last. */
  rest?: boolean
}

/** A breakdown: each row's label, a bar for its share, and its count, the counts adding up to the figure. */
export function BreakdownRows({ rows, label }: { rows: BreakdownRow[]; label: string }) {
  const total = rows.reduce((sum, r) => sum + Math.max(0, r.weight), 0)
  return (
    // role="list": Safari drops a list's semantics once its bullets are styled away
    <ul role="list" aria-label={label} className="grid grid-cols-[minmax(0,1fr)_80px_44px] gap-x-2.5 gap-y-1.5 text-[12.5px]">
      {rows.map(r => {
        const share = total > 0 ? Math.max(0, r.weight) / total : 0
        return (
          <li key={r.key} className="col-span-3 grid grid-cols-subgrid items-center">
            <span className={cn('truncate', r.rest ? 'text-text-3' : 'text-text')} title={r.label}>
              {r.label}
            </span>
            {/* A found row's bar is at least 3:1 against its track in both themes; a rest's is lighter, its count beside it.
                Forced colours would draw it in the panel's own colour, so there a found row's takes CanvasText, and a rest's
                GrayText at full opacity, as By time's zero dash does (UX, retake10 rulings 3b and R11 rulings iii) */}
            <span aria-hidden="true" className="h-1.5 overflow-hidden rounded-[3px] bg-surface-2">
              <i
                className={cn(
                  'block h-full bg-text-3',
                  r.rest ? 'opacity-30 forced-colors:bg-[GrayText] forced-colors:opacity-100' : 'opacity-80 forced-colors:bg-[CanvasText]',
                )}
                style={{ width: `${share * 100}%` }}
              />
            </span>
            {/* The space keeps the label apart from the count when the row is read out: "502 Bad Gateway 291". In a grid it takes no room */}{' '}
            <span className={cn('text-right tabular-nums', r.rest ? 'text-text-3' : 'text-text')}>{r.count}</span>
          </li>
        )
      })}
    </ul>
  )
}
