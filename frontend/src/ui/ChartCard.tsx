import { Component, createRef, forwardRef, useCallback, useRef, useState, type ReactNode } from 'react'
import { FOCUS_VISIBLE, takesFocus } from '@/lib/focus'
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
   * the one that went, which named the range before. Without it, the name the chart had as it went.
   */
  label?: string
  /**
   * Whether the person has moved on since a close put focus on the chart (OwedFocus's movedOn), the draw that takes the
   * chart out still to come: the chart's focus is then not handed on, a move that would have waited. Read as that
   * draw begins.
   */
  focusLetGo?: () => boolean
  className?: string
  children: ReactNode
}

/** What a ChartCard shows of its chart's read: loading, error and onRetry, as its props have them. */
export interface ChartRead {
  loading: boolean
  error: Error | null
  onRetry: () => void
}

/**
 * The parts of a chart's read (a TanStack query's result) that decide what its card shows. errorUpdatedAt says which
 * failure the query last had: kept as a read on the same query starts again, never on another query's (another range).
 * No failure yet is 0, as TanStack has it. isFetching: a read on its way, figures held or not (isLoading where it isn't given). failureReason: why the read's
 * last try failed, while the read is still trying again (TanStack's retries), until it gives up (error) or succeeds.
 */
export interface ChartQuery {
  data: unknown
  error: Error | null
  isLoading: boolean
  isFetching?: boolean
  failureReason?: Error | null
  errorUpdatedAt: number
  refetch: () => unknown
}

/** How a card reads its query. holdFigures: keep drawing the figures it has, whatever its reads do since. */
export interface ChartReadOptions {
  holdFigures?: boolean
}

/**
 * What a chart's card shows of its read. A read that fails shows the failed state, with Try again, whether it was the
 * first load or a refresh of figures already drawn: a line that stopped coming in, its last segment dropping, would
 * read as traffic falling off. A refresh nobody asked for (the page's 30 s refetch, a window-focus refetch, any
 * background read) keeps the failed state and Try again on screen, as they were, whatever it does: the placeholder
 * shows only on a first load and on the person's own Try again. So a card whose read keeps failing doesn't blink to
 * loading every 30 s, and nothing it held moves: if such a refresh fails again, nothing changes on screen and focus
 * stays where it is; if it succeeds, the chart takes Try again's place, and its focus, in place (ChartCard). A read
 * with no figures yet for the query in hand (the page's first, or another range's) is a first load. A refresh with
 * figures drawn keeps drawing them until its first try fails: the failed state shows then, as the read tries again,
 * since a read the app retries can take a minute to give up; a try that succeeds brings the chart back. A first load
 * keeps its placeholder until the read is done. With holdFigures (a drill-down open on the chart, its figures frozen),
 * the figures drawn stay, a read that fails or not, until it's let go.
 */
export function useChartRead(read: ChartQuery, { holdFigures = false }: ChartReadOptions = {}): ChartRead {
  // The person's own Try again, from its press until the read it asked for is done
  const [asked, setAsked] = useState(false)
  // The failed state on screen: its error, and which failure of the query that was (errorUpdatedAt). Null for a try that
  // failed with the read still trying again: the query has no time for it yet, and no other query's time is the same
  const [failed, setFailed] = useState<{ error: Error; at: number | null } | null>(null)
  // TanStack keeps the error of a failed refresh beside the figures held, through the reads after it, until one succeeds;
  // while a refresh with figures held tries again, its failed try says so
  const held = read.data !== undefined
  const error = held && holdFigures ? null : (read.error ?? (held ? (read.failureReason ?? null) : null))
  const fetching = read.isFetching ?? read.isLoading
  // A failure not on screen yet: another one (errorUpdatedAt), or another message
  const at = read.error ? read.errorUpdatedAt : null
  if (error != null && (failed == null || failed.at !== at || failed.error.message !== error.message)) {
    setFailed({ error, at })
  }
  // Figures in from a read that succeeded, or another query in hand (another range's, its last failure not this one):
  // done with that failure, so a range read again later, that query's failure kept, loads as a first load
  if (error == null && failed != null && (read.data !== undefined || failed.at !== read.errorUpdatedAt)) setFailed(null)
  if (asked && !fetching) setAsked(false)
  // A read on its way again for the query whose failure is on screen, with no figures, nobody having asked: keep that
  // on screen (TanStack clears the error of a query with no figures as it reads again)
  const unasked = read.isLoading && error == null && !asked && failed != null && failed.at === read.errorUpdatedAt
  // The person's own Try again on its way: the placeholder, whatever the query holds
  const retrying = asked && fetching
  const { refetch } = read
  return {
    loading: retrying || (read.isLoading && !unasked),
    error: retrying ? null : (error ?? (unasked ? failed.error : null)),
    onRetry: () => {
      setAsked(true)
      void refetch()
    },
  }
}

/** A titled card holding one chart: the chart once its data is in, a placeholder until then, or why it isn't there. */
export const ChartCard = forwardRef<HTMLDivElement, ChartCardProps>(function ChartCard(
  { title, description, loading, error, onRetry, height = 190, as = 'h2', selected = false, label, focusLetGo, className, children },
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
      <ChartPlace
        card={card}
        shows={error ? 'failed' : loading ? 'placeholder' : 'chart'}
        height={height}
        label={label}
        focusLetGo={focusLetGo}
      >
        {error ? (
          <p className="flex items-center justify-center text-center text-[13px] text-text-2" style={{ height }}>
            <span>
              Couldn&apos;t load this chart. {asSentence(error.message)}{' '}
              <button type="button" onClick={onRetry} className={RETRY}>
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

/**
 * The server's message, read as a sentence: if it doesn't end in . ! or ?, a full stop is added, so the failed state
 * reads "Couldn't load this chart. API error: 500. Try again". A message with no words gets none.
 */
function asSentence(message: string): string {
  const said = message.trimEnd()
  return said === '' || /[.!?]$/.test(said) ? said : `${said}.`
}

/**
 * Try again, the failed state's one control: the design system's ring, as the app's other buttons have it, never the
 * browser's own. Focus comes to it from the chart or its placeholder, with the ring after a key. Tailwind's
 * focus:outline-none otherwise: a transparent outline while it has focus, which forced colours draw.
 */
const RETRY =
  'font-medium text-accent-text hover:underline focus:outline-none focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent'

/** What the card's place for its chart holds: the chart, a placeholder while its data is on its way, or why it isn't there. */
type Shows = 'chart' | 'placeholder' | 'failed'

/**
 * Focus in the card's place as a draw began that changes what it shows (the chart, Try again, or the placeholder had
 * it): the accessible name of what had it, and whether its ring showed. Read before the draw changes the page.
 */
interface Held {
  name: string | null
  ring: boolean
}

/**
 * Whether the element draws the ring now: as the browser decides it (:focus-visible), or as takesFocus asked for it
 * where the browser doesn't read focus()'s focusVisible (its attribute), as a key's close of a panel beside the chart
 * gives the chart focus back.
 */
function ringShows(el: Element): boolean {
  try {
    return el.matches(FOCUS_VISIBLE)
  } catch {
    return false
  }
}

/** Nothing has focus: it's on the page itself, where it falls as the element that had it goes. */
function focusFree(): boolean {
  return document.activeElement == null || document.activeElement === document.body
}

/** Focus on `el` with no scroll, with the ring or without it as said, in every engine (takesFocus). */
function focusAsBefore(el: HTMLElement, ring: boolean): void {
  takesFocus(el, ring, { preventScroll: true })
}

/** What takes focus in the card's place for its chart: the chart (or the figure saying it has no data), or Try again. */
const FOCUSABLE = '[tabindex], a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled])'

/**
 * The ring the chart has, which its placeholder has while it holds the chart's focus: on the placeholder's own element,
 * which never pulses, so the ring is never faded by the pulse inside it. With focus and no ring, forced colours draw
 * focus:outline-none's transparent outline, as on the chart.
 */
const RING = 'rounded-token-sm focus:outline-none focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent'

interface ChartPlaceProps {
  card: { readonly current: HTMLElement | null }
  shows: Shows
  height: number
  /** The name of the chart on the page's range (ChartCard's label). */
  label?: string
  /** ChartCard's focusLetGo. */
  focusLetGo?: () => boolean
  /** The chart, or the failed state: what the place shows when it isn't the placeholder. */
  children: ReactNode
}

/**
 * The card's place for its chart, which keeps focus across all its own states: the chart, its placeholder and the failed
 * state. Whatever holds focus as it gives way hands it, with no scroll, to whatever
 * takes its place, and the ring shows afterwards only if it showed before:
 * - the chart, as its range moves and its new figures are on their way, to its placeholder, which carries the name of
 *   the chart that's coming, the page's label for its new range, and aria-busy, outside the Tab order;
 * - the chart, its figures failing with no placeholder between, to Try again;
 * - Try again, pressed (a key or a click), to the placeholder, as the chart's stand-in again;
 * - the placeholder to the chart on the new range, or to Try again when the read fails again.
 * A chart that takes no focus takes none from its placeholder either: focus is left where it fell. So the SLO page's
 * charts nobody picks on take focus from a script (TimeChart's takesFocus), and the hand-off never stops half way, the
 * placeholder announced and focus then lost to the page.
 *
 * Only what had focus as the draw that takes it out began hands it on: focus put on the chart by that same draw, as it
 * goes (a drill-down panel closing beside it, which sends focus back to it), isn't the chart's to keep, and falls to the
 * page with it, as before. And if focus has moved elsewhere meanwhile, nothing moves. Focus a close put on the chart
 * (the docked panel's Close or Escape, with the top bar's range on its way) is the chart's once it's there: the
 * placeholder keeps it, and an input after that moves nothing. But where the person moved on after the close, before
 * the chart gave way (focusLetGo), the move to the placeholder would have waited for them, and isn't made. A
 * class for getSnapshotBeforeUpdate, the one place that reads the page as a draw begins, before any of it changes.
 */
class ChartPlace extends Component<ChartPlaceProps, { standIn: Held | null }> {
  state: { standIn: Held | null } = { standIn: null }
  readonly box = createRef<HTMLDivElement>()

  // The placeholder stands in for the chart only while it's drawn
  static getDerivedStateFromProps(props: ChartPlaceProps, state: { standIn: Held | null }) {
    return props.shows !== 'placeholder' && state.standIn ? { standIn: null } : null
  }

  // What had focus in the card's place, the chart, Try again or the placeholder, as a draw began that changes what it shows
  getSnapshotBeforeUpdate(prev: ChartPlaceProps): Held | null {
    if (prev.shows === this.props.shows) return null
    const focused = document.activeElement
    if (!(focused instanceof HTMLElement)) return null
    const card = this.props.card.current
    if (!card || focused === card || !card.contains(focused)) return null
    // The chart's focus from a close, let go by the person before this draw: not handed on
    if (prev.shows === 'chart' && this.props.focusLetGo?.()) return null
    return { name: focused.getAttribute('aria-label'), ring: ringShows(focused) }
  }

  componentDidUpdate(_prev: ChartPlaceProps, prevState: { standIn: Held | null }, held: Held | null): void {
    // What had focus went with it, which fell to the page: what took its place takes it, the placeholder as the chart's
    // stand-in, or the chart or Try again, drawn now
    if (held && focusFree()) {
      if (this.props.shows === 'placeholder') this.setState({ standIn: held })
      else {
        const target = this.props.card.current?.querySelector<HTMLElement>(FOCUSABLE)
        if (target) focusAsBefore(target, held.ring)
      }
    }
    const { standIn } = this.state
    if (standIn && !prevState.standIn && this.box.current && focusFree()) focusAsBefore(this.box.current, standIn.ring)
  }

  render() {
    const { shows, height, label, children } = this.props
    if (shows !== 'placeholder') return children
    const { standIn } = this.state
    // The pulse is on an element of its own inside, so what holds focus and draws the ring never fades with it: the
    // ring stays a solid 2 px of the accent while the pulse runs on
    return (
      <div
        ref={this.box}
        aria-busy="true"
        {...(standIn ? { role: 'img', 'aria-label': label ?? standIn.name ?? undefined, tabIndex: -1 } : {})}
        className={standIn ? RING : 'rounded-token-sm'}
        style={{ height }}
      >
        <div className="h-full animate-pulse rounded-token-sm bg-surface-2" />
      </div>
    )
  }
}
