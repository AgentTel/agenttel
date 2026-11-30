import { Component, createRef, forwardRef, useCallback, useRef, type ReactNode } from 'react'
import { cn } from '@/lib/utils'
import { Card, SectionHeader } from './Card'

export interface ChartCardProps {
  title: string
  /** One line under the title: the step, the target, what the line counts. */
  description: string
  /** A placeholder at the chart's height until its data comes. */
  loading: boolean
  /** Data that didn't load: said in the chart's place, with Try again. */
  error?: Error | null
  onRetry?: () => void
  /** The chart's height, which the placeholder and the error keep, so the card doesn't jump. */
  height?: number
  /** h2 for a section of the page; h3 under a heading of its own. */
  as?: 'h2' | 'h3'
  /** Its chart's drill-down panel is open: the card is outlined, so it's plain which chart the panel is for. */
  selected?: boolean
  /**
   * The chart's accessible name, as the chart on the page's range has it (timeChartName): the page's label, for the range
   * it reads now. While its placeholder holds the chart's focus it carries this, the name of the chart that's coming, not
   * the one that went, which named the range before (UX, R8 answers 1). Without it, the name the chart had as it went.
   */
  label?: string
  className?: string
  children: ReactNode
}

/** A titled card holding one chart: the chart once its data is in, a placeholder until then, or why it isn't there. */
export const ChartCard = forwardRef<HTMLDivElement, ChartCardProps>(function ChartCard(
  { title, description, loading, error, onRetry, height = 190, as = 'h2', selected = false, label, className, children },
  ref,
) {
  const card = useRef<HTMLDivElement | null>(null)
  const setCard = useCallback(
    (el: HTMLDivElement | null) => {
      card.current = el
      if (typeof ref === 'function') ref(el)
      else if (ref) ref.current = el
    },
    [ref],
  )
  return (
    <Card ref={setCard} className={cn('min-w-0', selected && 'outline outline-2 outline-offset-2 outline-accent', className)}>
      <SectionHeader as={as} title={title} description={description} />
      <ChartPlace card={card} shows={error ? 'failed' : loading ? 'placeholder' : 'chart'} height={height} label={label}>
        {error ? (
          <p className="flex items-center justify-center text-center text-[13px] text-text-2" style={{ height }}>
            <span>
              Couldn&apos;t load this chart. {error.message}{' '}
              <button type="button" onClick={onRetry} className="font-medium text-accent-text hover:underline">
                Try again
              </button>
            </span>
          </p>
        ) : (
          children
        )}
      </ChartPlace>
    </Card>
  )
})

/** What the card's place for its chart holds: the chart, a placeholder while its data is on its way, or why it isn't there. */
type Shows = 'chart' | 'placeholder' | 'failed'

/** The chart had focus as it gave way to its placeholder: its accessible name, and whether its ring showed. */
interface Held {
  name: string | null
  ring: boolean
}

/**
 * Read as a draw begins, before it changes the page: the chart with focus giving way to its placeholder (what it had),
 * or the placeholder with focus giving way (whether its ring showed).
 */
type Snapshot = { held: Held } | { ring: boolean } | null

/** Whether the element draws the ring now, as the browser decides it (:focus-visible). */
function ringShows(el: Element): boolean {
  try {
    return el.matches(':focus-visible')
  } catch {
    return false
  }
}

/** Nothing has focus: it's on the page itself, where it falls as the element that had it goes. */
function focusFree(): boolean {
  return document.activeElement == null || document.activeElement === document.body
}

/** Focus on `el` with no scroll, with the ring or without it as said. */
function focusAsBefore(el: HTMLElement, ring: boolean): void {
  const options: FocusOptions & { focusVisible: boolean } = { preventScroll: true, focusVisible: ring }
  el.focus(options)
}

/** What takes focus in the card's place for its chart: the chart (or the figure saying it has no data), or Try again. */
const FOCUSABLE = '[tabindex], a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled])'

/** The ring the chart has, which its placeholder has while it holds the chart's focus. */
const RING = 'rounded-token-sm focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent'

interface ChartPlaceProps {
  card: { readonly current: HTMLElement | null }
  shows: Shows
  height: number
  /** The name of the chart on the page's range (ChartCard's label). */
  label?: string
  /** The chart, or the failed state: what the place shows when it isn't the placeholder. */
  children: ReactNode
}

/**
 * The card's place for its chart, which keeps the chart's focus across its own reload (UX, R7 answers 2). A chart with
 * focus as it gives way to its placeholder (its range moved, its new figures on their way) leaves focus with the
 * placeholder, which carries the name of the chart that's coming, the page's label for its new range (UX, R8 answers 1),
 * and aria-busy, outside the Tab order. That hands focus on, with no
 * scroll, to whatever takes its place: the chart again, or the failed state's Try again. The ring shows afterwards only if
 * it showed before.
 *
 * The placeholder takes focus only when the chart had it as the draw that takes it out began: focus put on the chart by
 * that same draw, as it goes (a drill-down panel closing beside it, which sends focus back to it), isn't the chart's to
 * keep, and falls to the page with it, as before. And if focus has moved elsewhere meanwhile, nothing moves. A class for
 * getSnapshotBeforeUpdate, the one place that reads the page as a draw begins, before any of it changes.
 */
class ChartPlace extends Component<ChartPlaceProps, { standIn: Held | null }> {
  state: { standIn: Held | null } = { standIn: null }
  readonly box = createRef<HTMLDivElement>()

  // The placeholder stands in for the chart only while it's drawn
  static getDerivedStateFromProps(props: ChartPlaceProps, state: { standIn: Held | null }) {
    return props.shows !== 'placeholder' && state.standIn ? { standIn: null } : null
  }

  getSnapshotBeforeUpdate(prev: ChartPlaceProps): Snapshot {
    const focused = document.activeElement
    if (!(focused instanceof HTMLElement)) return null
    if (prev.shows === 'chart' && this.props.shows === 'placeholder') {
      const card = this.props.card.current
      if (!card || focused === card || !card.contains(focused)) return null
      return { held: { name: focused.getAttribute('aria-label'), ring: ringShows(focused) } }
    }
    if (prev.shows === 'placeholder' && this.props.shows !== 'placeholder') {
      return focused === this.box.current ? { ring: ringShows(focused) } : null
    }
    return null
  }

  componentDidUpdate(_prev: ChartPlaceProps, prevState: { standIn: Held | null }, snapshot: Snapshot): void {
    // The chart went with focus, which fell to the page with it: the placeholder takes it, as the chart's stand-in
    if (snapshot && 'held' in snapshot && focusFree()) this.setState({ standIn: snapshot.held })
    // The placeholder went with focus: whatever took its place, drawn now, takes it
    if (snapshot && 'ring' in snapshot && focusFree()) {
      const target = this.props.card.current?.querySelector<HTMLElement>(FOCUSABLE)
      if (target) focusAsBefore(target, snapshot.ring)
    }
    const { standIn } = this.state
    if (standIn && !prevState.standIn && this.box.current && focusFree()) focusAsBefore(this.box.current, standIn.ring)
  }

  render() {
    const { shows, height, label, children } = this.props
    if (shows !== 'placeholder') return children
    const { standIn } = this.state
    return (
      <div
        ref={this.box}
        aria-busy="true"
        {...(standIn ? { role: 'img', 'aria-label': label ?? standIn.name ?? undefined, tabIndex: -1 } : {})}
        className={cn('animate-pulse rounded-token-sm bg-surface-2', standIn && RING)}
        style={{ height }}
      />
    )
  }
}
