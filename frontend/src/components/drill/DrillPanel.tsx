import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type PointerEvent as ReactPointerEvent,
  type ReactNode,
  type RefObject,
} from 'react'
import { Link } from 'react-router-dom'
import * as RadixDialog from '@radix-ui/react-dialog'
import { ChevronLeft, ChevronRight, X } from 'lucide-react'
import { CLOSE, COPY_LINK, EARLIER, LATER, NBSP, OPEN_IN_TRACES, ZOOM_PAGE, afterEnds, panelTitle } from '@/lib/drillWords'
import { cn } from '@/lib/utils'
import { Button } from '@/ui/Button'
import { useToastRoom } from '@/ui/Toasts'
import { IN_PROGRESS } from '@/ui/timeBuckets'

/** The panel's width when it's docked beside the page: the span panel's. */
export const DRILL_PANEL_WIDTH = 420
/** A swipe down the sheet's top further than this closes it. */
const SWIPE_CLOSE_PX = 80

export interface DrillPanelProps {
  /** The chart's title, as its card has it: "Errors". */
  chart: string
  /** What the chart is of: "POST /payments availability". */
  subject: string
  /** The bucket or range: "12 Nov 14:30 – 14:45", or "12 Nov 14:15 – 15:00". */
  when: string
  /** A range's length, read after it as "in progress" is: "· 45 min". Not part of the panel's name. */
  length?: string | null
  /** The last bucket picked is still filling up. */
  inProgress?: boolean
  /** Docked on the right beside the page; otherwise a sheet from the bottom, the page dimmed behind it. */
  docked: boolean
  /** Move the selection back or on by its own length. Left out where it can't go (Later on the last bucket): its button stays, off. */
  onEarlier?: () => void
  onLater?: () => void
  /** Closes it: `by` is 'escape' when Escape did, its X or another way otherwise. */
  onClose: (by?: 'escape') => void
  /** Sets the page's range to the selection. */
  onZoom: () => void
  onCopyLink: () => void
  /** Where Open in Traces goes; there's no button without it. */
  tracesHref?: string | null
  /** The chart the panel is for, on its bucket: focus goes back to it when the panel closes. */
  returnFocus: () => HTMLElement | null
  /**
   * True once the chat has closed the panel, opening in its place (useDrillState holds the right edge for it): focus is
   * the chat's, which puts it straight in its question box, so the panel neither sends it back to the chart on the way
   * (its tooltip, the bucket read out again) nor leaves it on the page as it goes.
   */
  handedOff: { readonly current: boolean }
  /**
   * The page's record of the panel while it holds it back, the URL still having it: after the top bar's range has
   * moved, the page draws it again once its chart's new figures are in. Null while the panel is drawn or closed; set as
   * it goes, to whether it had focus then. Drawn again is a redraw, not an open: docked, it takes focus only if it had it
   * as it went and focus is still on the page, where it fell then; otherwise focus stays where the person has put it
   * since (the top bar's range control). The sheet is a dialog, which always has focus as it goes.
   */
  heldBack: { current: boolean | null }
  /** The sections. */
  children?: ReactNode
}

/**
 * What happened in a bucket or a range of a chart: a header naming the chart and the selection, with
 * Earlier, Later and Close; the sections, which scroll; and a footer that stays put. From 1024 px it's
 * docked on the right and the page stays usable beside it; narrower, it's a sheet from the bottom, as
 * a dialog is on a phone. Esc closes it and puts focus back on the chart.
 */
export function DrillPanel(props: DrillPanelProps) {
  return props.docked ? <DockedPanel {...props} /> : <SheetPanel {...props} />
}

/**
 * "· in progress" after the heading's time, as a length is after it ("· 45 min"): the dot and both words kept together
 * (NBSP), so they move to a new line together. The space before the dot stays a plain one.
 */
const IN_PROGRESS_AFTER = afterEnds(IN_PROGRESS.replace(/ /g, NBSP))

/** The panel's name, for the landmark or the dialog: "Errors, 12 Nov 14:30 – 14:45", in the heading's words. */
function panelLabel({ chart, when, inProgress }: DrillPanelProps): string {
  return `${chart}, ${when}${inProgress ? ` ${IN_PROGRESS_AFTER}` : ''}`
}

function DockedPanel(props: DrillPanelProps) {
  const { onClose, returnFocus, handedOff, heldBack } = props
  const panel = useRef<HTMLElement>(null)
  const heading = useRef<HTMLHeadingElement>(null)
  const back = useRef(returnFocus)
  useEffect(() => {
    back.current = returnFocus
  })

  // Opening puts focus on the heading; moving the panel leaves focus where it is, and so does drawing it again after the
  // page held it back, unless it had focus as it went and nothing has taken it since. Decided once, as it's drawn, on
  // the record the page had then: in development, strict mode mounts it twice, and the first one goes as Back would
  const drawnOn = useRef(heldBack)
  const takesFocus = useRef<boolean | null>(null)
  useEffect(() => {
    if (takesFocus.current == null) {
      const had = drawnOn.current.current
      const free = document.activeElement == null || document.activeElement === document.body
      takesFocus.current = had == null || (had && free)
      drawnOn.current.current = null
    }
    if (takesFocus.current) heading.current?.focus({ preventScroll: true })
  }, [])

  // The toasts ("Link copied") sit in the page's corner beside the panel, not on its footer
  useToastRoom(DRILL_PANEL_WIDTH, 0)

  const dismiss = useCallback(
    (by?: 'escape') => {
      back.current()?.focus()
      onClose(by)
    },
    [onClose],
  )

  // Esc closes it from anywhere on the page, unless something nearer took the key: a menu, a dialog,
  // the toasts with focus in them, or the chart dropping a range being picked
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key !== 'Escape' || e.defaultPrevented) return
      e.preventDefault()
      dismiss('escape')
    }
    document.addEventListener('keydown', onKeyDown)
    return () => document.removeEventListener('keydown', onKeyDown)
  }, [dismiss])

  // Closed another way (Back) with focus inside: focus goes back to the chart, not to the page's top; closed by the
  // chat opening, it's the chat's. A layout effect, so the panel is still in the page when this runs. Whether it had
  // focus is kept for the page, in case it's only held back
  useLayoutEffect(() => {
    const el = panel.current
    const latest = back
    const chat = handedOff
    const held = heldBack
    return () => {
      const had = !!el?.contains(document.activeElement)
      held.current = had
      if (!chat.current && had) latest.current()?.focus()
    }
  }, [handedOff, heldBack])

  return (
    <aside
      ref={panel}
      aria-label={panelLabel(props)}
      data-print="hide"
      className="fixed bottom-0 right-0 top-10 z-30 flex flex-col border-l border-line bg-surface text-text"
      style={{ width: DRILL_PANEL_WIDTH }}
    >
      <PanelHeader {...props} onClose={dismiss} heading={heading} />
      <PanelBody>{props.children}</PanelBody>
      <PanelFooter {...props} />
    </aside>
  )
}

function SheetPanel(props: DrillPanelProps) {
  const { onClose, returnFocus, handedOff } = props
  const heading = useRef<HTMLHeadingElement>(null)
  const swipe = useRef<{ id: number; y: number } | null>(null)

  // Touch only: a mouse drag over the header selects its words
  const onPointerDown = (e: ReactPointerEvent) => {
    swipe.current = e.pointerType === 'mouse' ? null : { id: e.pointerId, y: e.clientY }
  }
  const onPointerUp = (e: ReactPointerEvent) => {
    const start = swipe.current
    swipe.current = null
    if (start && start.id === e.pointerId && e.clientY - start.y > SWIPE_CLOSE_PX) onClose()
  }

  return (
    <RadixDialog.Root open onOpenChange={open => !open && onClose()}>
      <RadixDialog.Portal>
        <RadixDialog.Overlay data-print="hide" className="fixed inset-0 z-50 bg-scrim" />
        <RadixDialog.Content
          aria-label={panelLabel(props)}
          // Named by the chart and the selection together, not by the heading alone
          aria-labelledby={undefined}
          aria-describedby={undefined}
          data-print="hide"
          // Escape closes it here, as the dialog would, saying so (taken, the dialog leaves it be)
          onEscapeKeyDown={e => {
            e.preventDefault()
            onClose('escape')
          }}
          onOpenAutoFocus={e => {
            e.preventDefault()
            heading.current?.focus()
          }}
          onCloseAutoFocus={e => {
            e.preventDefault()
            // Back on the chart, unless the chat opening closed it: focus is in its question box
            if (!handedOff.current) returnFocus()?.focus()
          }}
          className="fixed inset-x-0 bottom-0 z-50 flex h-[90dvh] flex-col overflow-hidden rounded-t-2xl border border-line bg-surface pb-[env(safe-area-inset-bottom)] text-text shadow-pop focus:outline-none"
        >
          <div
            className="flex-none touch-none"
            onPointerDown={onPointerDown}
            onPointerUp={onPointerUp}
            onPointerCancel={() => (swipe.current = null)}
          >
            <div aria-hidden="true" className="mx-auto mt-2 h-1 w-9 rounded-sm bg-line-strong" />
            <PanelHeader {...props} heading={heading} sheet />
          </div>
          <PanelBody>{props.children}</PanelBody>
          <SheetFooter {...props} />
        </RadixDialog.Content>
      </RadixDialog.Portal>
    </RadixDialog.Root>
  )
}

// aria-disabled, not disabled, where the selection can't go further: a disabled button would drop keyboard focus
// to the page as Later reached the last bucket
const STEP_BUTTON =
  'grid h-control w-control flex-none place-items-center rounded-lg border border-line bg-surface text-text-3 transition-colors ' +
  'hover:bg-surface-2 hover:text-text aria-disabled:cursor-not-allowed aria-disabled:opacity-[.45] ' +
  'aria-disabled:hover:bg-surface aria-disabled:hover:text-text-3 ' +
  'focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent'

/** What follows the heading's time, quieter than it: a range's length, "in progress". */
const AFTER_WHEN = 'text-[13px] font-normal text-text-3'

const CLOSE_BUTTON =
  'grid h-control w-control flex-none place-items-center rounded-lg text-text-3 hover:bg-surface-2 hover:text-text ' +
  'focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent'

function PanelHeader({
  chart,
  subject,
  when,
  length,
  inProgress,
  onEarlier,
  onLater,
  onClose,
  heading,
  sheet = false,
}: DrillPanelProps & { heading: RefObject<HTMLHeadingElement>; sheet?: boolean }) {
  // Opening puts focus here: after Enter on the chart, the ring the app gives keyboard focus shows where it is. It
  // hugs the heading, 3 px under the eyebrow's last line: its 2 px fall in that gap, never across the eyebrow's
  // words. 2 px of padding each side, which the margin takes back, keep it as far off the heading's words at the sides
  // as before; above and below them it's 2 px nearer
  const title = (
    <h2
      ref={heading}
      tabIndex={-1}
      className={cn(
        '-mx-0.5 mt-[3px] break-words rounded-token-sm px-0.5 text-base font-semibold text-text outline-none',
        'focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-0 focus-visible:outline-accent',
      )}
    >
      {when}
      {length && <span className={AFTER_WHEN}> {afterEnds(length)}</span>}
      {inProgress && <span className={AFTER_WHEN}> {IN_PROGRESS_AFTER}</span>}
    </h2>
  )
  // Read out, never wrapped: its "· in progress" can keep plain spaces
  const moved = useMoveAnnouncement([when, length && afterEnds(length), inProgress ? `· ${IN_PROGRESS}` : null].filter(Boolean).join(' '))
  return (
    <div className={cn('flex items-start gap-2 border-b border-line px-4 pb-2.5', sheet ? 'pt-2' : 'pt-3')}>
      <div className="min-w-0 flex-1">
        <p className="text-xs text-text-3">{panelTitle(chart, subject)}</p>
        {sheet ? <RadixDialog.Title asChild>{title}</RadixDialog.Title> : title}
        {/* Earlier and Later, or another bucket picked, change the heading where focus isn't: say it */}
        <p aria-live="polite" className="sr-only">
          {moved}
        </p>
      </div>
      <StepButton label={EARLIER} onStep={onEarlier}>
        <ChevronLeft size={16} aria-hidden="true" />
      </StepButton>
      <StepButton label={LATER} onStep={onLater}>
        <ChevronRight size={16} aria-hidden="true" />
      </StepButton>
      <button type="button" aria-label={CLOSE} title={CLOSE} onClick={() => onClose()} className={CLOSE_BUTTON}>
        <X size={16} aria-hidden="true" />
      </button>
    </div>
  )
}

/** Earlier or Later: off where the selection can't go, and still focusable there. */
function StepButton({ label, onStep, children }: { label: string; onStep?: () => void; children: ReactNode }) {
  return (
    <button type="button" aria-label={label} title={label} aria-disabled={!onStep || undefined} onClick={onStep} className={STEP_BUTTON}>
      {children}
    </button>
  )
}

/**
 * The header's words once the panel has moved, for its live region; nothing until then, since opening puts
 * focus on the heading, which reads them.
 */
function useMoveAnnouncement(text: string): string {
  const [opened] = useState(text)
  const [moved, setMoved] = useState(false)
  if (!moved && text !== opened) setMoved(true)
  return moved ? text : ''
}

function PanelBody({ children }: { children?: ReactNode }) {
  return <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain">{children}</div>
}

const TRACES_LINK =
  'inline-flex h-control flex-none items-center justify-center whitespace-nowrap rounded-lg border border-line-strong bg-surface px-3 ' +
  'text-[13px] font-medium text-accent-text transition-colors hover:bg-surface-2 ' +
  'focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent'

/** The sheet's footer, which spans the window: the toasts ("Link copied") sit above it rather than on its buttons. */
function SheetFooter(props: DrillPanelProps) {
  const footer = useRef<HTMLDivElement>(null)
  useToastRoom(0, useHeightToSheetBottom(footer))
  return <PanelFooter {...props} footer={footer} />
}

/**
 * How far the footer's top is above the bottom of the sheet that holds it, the window's: its height and the safe area
 * under it, measured again as it wraps or the window changes size. 0 until it's laid out.
 */
function useHeightToSheetBottom(footer: RefObject<HTMLElement>): number {
  const [height, setHeight] = useState(0)
  useLayoutEffect(() => {
    const el = footer.current
    if (!el) return
    const measure = () => {
      const sheet = el.closest('[role="dialog"]') ?? el
      setHeight(Math.max(0, Math.round(sheet.getBoundingClientRect().bottom - el.getBoundingClientRect().top)))
    }
    measure()
    const watch = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(measure)
    watch?.observe(el)
    window.addEventListener('resize', measure)
    return () => {
      watch?.disconnect()
      window.removeEventListener('resize', measure)
    }
  }, [footer])
  return height
}

/** The actions, at the bottom while the sections scroll. */
function PanelFooter({ tracesHref, onZoom, onCopyLink, footer }: DrillPanelProps & { footer?: RefObject<HTMLDivElement> }) {
  const zoom = useRef<HTMLButtonElement>(null)
  const traces = useFocusNextOnGoing(zoom)
  return (
    <div ref={footer} className="flex flex-none flex-wrap gap-2 border-t border-line bg-surface px-4 py-2.5">
      {tracesHref && (
        <Link ref={traces} to={tracesHref} className={TRACES_LINK}>
          {OPEN_IN_TRACES}
        </Link>
      )}
      <Button ref={zoom} onClick={onZoom}>{ZOOM_PAGE}</Button>
      <Button onClick={onCopyLink}>{COPY_LINK}</Button>
    </div>
  )
}

/**
 * A ref for a control that can go while it has focus: Open in Traces comes with the figures, and goes once the list is
 * in holding none because it has nothing to list. Focus then moves on to `next`, the control after it, rather than to
 * the page. React lets go of the ref just before the control leaves the page, with focus still on it; focus moves once
 * it has gone.
 */
function useFocusNextOnGoing(next: RefObject<HTMLElement>): (el: HTMLElement | null) => void {
  const el = useRef<HTMLElement | null>(null)
  const went = useRef(false)
  useLayoutEffect(() => {
    if (!went.current) return
    went.current = false
    next.current?.focus()
  })
  return useCallback((node: HTMLElement | null) => {
    if (!node && el.current && el.current === document.activeElement) went.current = true
    el.current = node
  }, [])
}
