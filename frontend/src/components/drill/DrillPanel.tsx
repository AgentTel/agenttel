import {
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
  type MouseEvent as ReactMouseEvent,
  type PointerEvent as ReactPointerEvent,
  type ReactNode,
  type RefObject,
} from 'react'
import { Link } from 'react-router-dom'
import * as RadixDialog from '@radix-ui/react-dialog'
import { ChevronLeft, ChevronRight, X } from 'lucide-react'
import { CLOSE, COPY_LINK, EARLIER, LATER, NBSP, OPEN_IN_TRACES, ZOOM_PAGE, afterEnds, panelTitle } from '@/lib/drillWords'
import { takesFocus } from '@/lib/focus'
import { cn } from '@/lib/utils'
import { Button, OFF_FACE } from '@/ui/Button'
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
  /**
   * Closes it, `by` saying how: Escape, a key on its X, or a pointer. `fromPanel`: focus was in the panel as it closed,
   * so the close sends focus back to the chart: always for the sheet, a dialog, and the docked panel's X; Escape on the
   * docked panel only with focus in it. Escape from elsewhere on the page closes it and moves no focus.
   */
  onClose: (by: ClosedBy, fromPanel: boolean) => void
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
   * it goes, to whether it had focus then, and by the page to false once the person moves on meanwhile (onMovingOn).
   * Drawn again is a redraw, not an open: docked, it takes focus only if it had it as it went, the person hasn't moved
   * on since, and focus is still on the page, where it fell then; otherwise focus stays where the person has put it
   * since (the top bar's range control), or left it. The sheet is a dialog, which always has focus as it goes, so it
   * sets it true.
   */
  heldBack: { current: boolean | null }
  /** The sections. */
  children?: ReactNode
}

/**
 * How a close came: Escape; Enter or Space on the X (a key); or a pointer, a click or a tap on the X, a swipe down the
 * sheet, a click on the page dimmed behind it.
 */
export type ClosedBy = 'escape' | 'key' | 'pointer'

/** The pointers a click names, where it's a PointerEvent; a click from a key names none (""). */
const POINTERS = new Set(['mouse', 'pen', 'touch'])

/**
 * How a click on the X came, from the click itself: Enter and Space make one with no pointer, its count of clicks
 * (detail) 0 and no pointer named; a mouse's or a touch's counts 1 or more, and names its pointer where the click is a
 * PointerEvent.
 */
export function clickedBy(e: ReactMouseEvent): ClosedBy {
  const pointer = (e.nativeEvent as { pointerType?: unknown }).pointerType
  return e.detail === 0 && !POINTERS.has(String(pointer)) ? 'key' : 'pointer'
}

/** True while focusBack moves focus: a move a close makes, not the person (see OwedFocus). */
let movingBack = false

/**
 * Focus back on the chart as a close sends it there, the one place the X and Escape share: with the ring after a key's
 * close (Escape, Enter or Space on the X) and none after a pointer's, decided by the close itself (UX's Y2), whatever
 * the browser would draw for a focus a script moves (Firefox draws the ring for one after a click, so a pointer's close
 * says none). Through takesFocus, as the chat's close gives focus back to the chart it opened in place of: focus()'s
 * focusVisible where the engine reads it, and the attribute the ring's rules also match where it doesn't, so every
 * engine draws the ring a key's close asks for. Closed neither way (Back), the browser decides, as for any focus a
 * script moves.
 */
export function focusBack(el: HTMLElement | null, by: ClosedBy | null): void {
  if (el == null) return
  movingBack = true
  try {
    if (by == null) el.focus()
    else takesFocus(el, by !== 'pointer')
  } finally {
    movingBack = false
  }
}

/**
 * Focus a close owes the chart while the chart can't take it yet (its figures on their way, or its page still to come
 * in): `on` where the close was made, `by` how it came, for focusBack. A close moves focus only when focus was in a panel
 * that closed (UX, R5 answers, and R6 answers, with no exception): owed only then, never for a close from elsewhere on
 * the page (the docked panel's Escape with focus outside it, focus on the chart already included), which leaves focus
 * where it is. Let go on any input from the person after the close (UX, R5 answers 5): a pointer pressed, the wheel, a
 * touch, a key other than the closing one itself (held down, its repeats are still that key), or focus moved elsewhere
 * by anything but focusBack. Never moves focus or scrolls after they've moved
 * on. An Escape that nothing takes isn't moving on: it asks for the close that was made (the drill-down's own key, as
 * after Zoom page to this, the panel gone a moment before it), and what's owed is paid, as it would be had the panel
 * still been there to take it. One something takes (a menu, a dialog, the URL's hold closing a drill-down, which owes
 * its own) is the person's move elsewhere, and lets it go. The listeners are the document's, in the capture phase, added
 * as the close is made: the event that made it, a key or a click, has passed the document by then, or is there now, and
 * isn't heard.
 *
 * A close from the docked panel puts focus on the chart at once, as it's made. With the top bar's range on its way, the
 * chart then gives way to its placeholder, which keeps that focus and hands it on in place, with no scroll, to the chart
 * on the new range (ChartCard; UX, R7 answers 2). Landing on the placeholder in the same task as the close, nothing waits,
 * so nothing is left for an input to let go: a wheel, a touch or another key after that moves nothing, and focus ends on
 * the new chart (UX, R8 answers 2, in place of R5's rule on that path). Where the placeholder comes in a later task (the
 * router draws the new range in a transition), the move to it waits, and R5's rule applies to it as to any move that
 * waits: any input from the person after the close and before then (movedOn) means the card hands the chart's focus on
 * to nothing, and it falls to the page as the chart goes. Only focus actually moving elsewhere stops the hand-off once
 * the placeholder has it.
 */
export interface OwedFocus<T> {
  owe: (on: T, by: ClosedBy | null) => void
  /** What's owed, or null. */
  owed: () => { on: T; by: ClosedBy | null } | null
  /** Paid, or let go. */
  drop: () => void
  /**
   * True once the person has let go of what a close owed, by any input above, until the page has drawn another location
   * than the one the close was made on (settle): the chart's card then hands none of the focus that close put on the
   * chart to its placeholder, a move that would have waited for the person (UX, R5 answers 5; R8 answers 2).
   */
  movedOn: () => boolean
  /** The page has drawn `at`: a close made on another location has been drawn, and whatever the person did since with it. */
  settle: (at: T) => void
}

const LET_GO_ON = ['pointerdown', 'wheel', 'touchstart', 'keydown', 'focusin'] as const

/**
 * Runs `then` once `e` has been through the page: at the window as it comes back, after every listener the page has, or,
 * stopped on its way there, once its dispatch is done.
 */
function whenThrough(e: Event, then: () => void): void {
  let done = false
  const run = () => {
    if (done) return
    done = true
    window.removeEventListener(e.type, back)
    window.clearTimeout(timer)
    then()
  }
  const back = (seen: Event) => {
    if (seen === e) run()
  }
  window.addEventListener(e.type, back)
  const timer = window.setTimeout(run, 0)
}

export function createOwedFocus<T>(): OwedFocus<T> {
  let owed: { on: T; by: ClosedBy | null } | null = null
  let stop: (() => void) | null = null
  // Where the close was made whose focus the person let go, until the page has drawn past it
  let movedOnAt: { on: T } | null = null
  const release = () => {
    owed = null
    stop?.()
    stop = null
  }
  const drop = () => {
    release()
    movedOnAt = null
  }
  // The person moved on: what's owed goes, and the chart's focus that close put there isn't handed on
  const personMovedOn = () => {
    const was = owed
    release()
    if (was) movedOnAt = { on: was.on }
  }
  const letGo = (e: Event) => {
    if (e.type === 'keydown' && (e as KeyboardEvent).repeat) return
    if (e.type === 'focusin' && movingBack) return
    if (e.type === 'keydown' && (e as KeyboardEvent).key === 'Escape') {
      // Whether something takes it is known once it has been through the page: last of all, at the window as it comes
      // back (or, stopped on its way, once it's done). Owed anew since (the URL's hold closing a drill-down), that stays
      const was = owed
      whenThrough(e, () => {
        if (e.defaultPrevented && owed === was) personMovedOn()
      })
      return
    }
    personMovedOn()
  }
  const owe = (on: T, by: ClosedBy | null) => {
    drop()
    owed = { on, by }
    if (typeof document === 'undefined') return
    for (const type of LET_GO_ON) document.addEventListener(type, letGo, { capture: true, passive: true })
    stop = () => {
      for (const type of LET_GO_ON) document.removeEventListener(type, letGo, { capture: true })
    }
  }
  const settle = (at: T) => {
    if (movedOnAt && movedOnAt.on !== at) movedOnAt = null
  }
  return { owe, owed: () => owed, drop, movedOn: () => movedOnAt != null, settle }
}

const MOVING_ON = ['pointerdown', 'wheel', 'touchstart', 'keydown'] as const

/**
 * Listens for the person moving on while the page holds its panel back (its chart's figures on their way after the top
 * bar's range has moved): drawn again once they're in, the panel takes focus back and the page keeps its card in view,
 * a move that waits, so R5's rule holds for it as for any move that waits (UX, R5 answers 5, and R8 answers 2): any
 * input from the person meanwhile, and it isn't made. A pointer pressed, the wheel, a touch, or a key, but not a held
 * key's repeats, nor Escape, the hold's own key, which closes the drill-down the panel is held for, as its X would
 * (useHeldDrillEscape). Focus moved elsewhere needs no listening: the panel drawn again reads where focus is then. The
 * listeners are the document's, in the capture phase. Calls `then` once, at the first such input; the function returned
 * stops listening.
 */
export function onMovingOn(then: () => void): () => void {
  if (typeof document === 'undefined') return () => {}
  const stop = () => {
    for (const type of MOVING_ON) document.removeEventListener(type, heard, { capture: true })
  }
  const heard = (e: Event) => {
    if (e.type === 'keydown' && ((e as KeyboardEvent).repeat || (e as KeyboardEvent).key === 'Escape')) return
    stop()
    then()
  }
  for (const type of MOVING_ON) document.addEventListener(type, heard, { capture: true, passive: true })
  return stop
}

/**
 * What happened in a bucket or a range of a chart: a header naming the chart and the selection, with
 * Earlier, Later and Close; the sections, which scroll; and a footer that stays put. From 1024 px it's
 * docked on the right and the page stays usable beside it; narrower, it's a sheet from the bottom, as
 * a dialog is on a phone. Esc closes it, and puts focus back on the chart when focus was in it.
 */
export function DrillPanel(props: DrillPanelProps) {
  // Whether the panel itself is going, or only its form changes as the window widens or narrows past where it docks (a
  // sheet becomes the docked panel, or the other way; Chromium taking a full-page screenshot gives the page a window 1 px
  // wide for a moment, and the docked panel is a sheet for that moment): that's not a close, and focus stays in the
  // panel, on the new form's heading. Set as the panel goes, before the form in it hears it is going (React lets go of a parent's layout
  // effects before its children's)
  const going = useRef(false)
  useLayoutEffect(() => {
    going.current = false
    return () => {
      going.current = true
    }
  }, [])
  return props.docked ? <DockedPanel {...props} going={going} /> : <SheetPanel {...props} going={going} />
}

/** The panel's form, told whether the panel itself is going (DrillPanel). */
type FormProps = DrillPanelProps & { going: { readonly current: boolean } }

/**
 * "· in progress" after the heading's time, as a length is after it ("· 45 min"): the dot and both words kept together
 * (NBSP), so they move to a new line together. The space before the dot stays a plain one.
 */
const IN_PROGRESS_AFTER = afterEnds(IN_PROGRESS.replace(/ /g, NBSP))

/** The panel's name, for the landmark or the dialog: "Errors, 12 Nov 14:30 – 14:45", in the heading's words. */
function panelLabel({ chart, when, inProgress }: DrillPanelProps): string {
  return `${chart}, ${when}${inProgress ? ` ${IN_PROGRESS_AFTER}` : ''}`
}

function DockedPanel(props: FormProps) {
  const { onClose, returnFocus, handedOff, heldBack, going } = props
  const panel = useRef<HTMLElement>(null)
  const heading = useRef<HTMLHeadingElement>(null)
  const back = useRef(returnFocus)
  useEffect(() => {
    back.current = returnFocus
  })

  // Opening puts focus on the heading; moving the panel leaves focus where it is, and so does drawing it again after the
  // page held it back, unless it had focus as it went, nothing has taken it since and the person hasn't moved on meanwhile
  // (the page's record says false then; onMovingOn). Decided once, as it's drawn, on
  // the record the page had then: in development, strict mode mounts it twice, and the first one goes as Back would
  const drawnOn = useRef(heldBack)
  const focusesHeading = useRef<boolean | null>(null)
  useEffect(() => {
    if (focusesHeading.current == null) {
      const had = drawnOn.current.current
      const free = document.activeElement == null || document.activeElement === document.body
      focusesHeading.current = had == null || (had && free)
      drawnOn.current.current = null
    }
    if (focusesHeading.current) heading.current?.focus({ preventScroll: true })
  }, [])

  // The toasts ("Link copied") sit in the page's corner beside the panel, not on its footer
  useToastRoom(DRILL_PANEL_WIDTH, 0)

  // Its X, or Escape with focus in it: focus back on the chart, then closed. Escape with focus anywhere else on the page,
  // the chart included, only closes it: focus stays where it is, its ring as it was, and the page doesn't scroll (UX, R6
  // answers: a close moves focus only when focus was in a panel that closed)
  const dismiss = useCallback(
    (by: ClosedBy, fromPanel = true) => {
      if (fromPanel) focusBack(back.current(), by)
      onClose(by, fromPanel)
    },
    [onClose],
  )

  // Esc closes it from anywhere on the page, unless something nearer took the key: a menu, a dialog,
  // the toasts with focus in them, or the chart dropping a range being picked. In it: on one of its controls, or on the
  // panel itself or its sections' scroller after a click on its text
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key !== 'Escape' || e.defaultPrevented) return
      e.preventDefault()
      dismiss('escape', !!panel.current?.contains(document.activeElement))
    }
    document.addEventListener('keydown', onKeyDown)
    return () => document.removeEventListener('keydown', onKeyDown)
  }, [dismiss])

  // Closed another way (Back) with focus inside: focus goes back to the chart, not to the page's top; closed by the
  // chat opening, it's the chat's. A layout effect, so the panel is still in the page when this runs. Whether it had
  // focus is kept for the page, in case it's only held back, and for the sheet it becomes as the window narrows, which
  // takes focus on its heading: no stop on the chart on the way there
  useLayoutEffect(() => {
    const el = panel.current
    const latest = back
    const chat = handedOff
    const held = heldBack
    const leaving = going
    return () => {
      const had = !!el?.contains(document.activeElement)
      held.current = had
      if (!chat.current && had && leaving.current) focusBack(latest.current(), null)
    }
  }, [handedOff, heldBack, going])

  return (
    // tabIndex -1: a click on its plain text, on no control, puts focus in it (on the panel itself, or on its sections'
    // scroller for a click in them), so Escape then counts as from the panel and sends focus to the chart with the ring,
    // as a key's close does (UX, R7 answers 1). Never a Tab stop, and never the ring: only its controls and a key's
    // close draw one, so none here, after a click or a script's focus alike. A click on a control in it still puts focus
    // on that control. The app also puts focus back here, where a click had put it: the toasts give it back as Escape
    // leaves them (Toasts' takeEscape, and sonner's own), and a copy's fallback as it ends (copyText, Copy link with the
    // focus left here, as Safari leaves it). Tailwind's focus:outline-none: a transparent outline only while it has focus,
    // which forced colours draw, so those readers see where focus landed, and nothing at all while it hasn't (UX, R9
    // answers 3: forced colours outline what has focus, and nothing else; the unconditional outline-none drew one always)
    <aside
      ref={panel}
      aria-label={panelLabel(props)}
      tabIndex={-1}
      data-print="hide"
      className="fixed bottom-0 right-0 top-10 z-30 flex flex-col border-l border-line bg-surface text-text focus:outline-none"
      style={{ width: DRILL_PANEL_WIDTH }}
    >
      <PanelHeader {...props} onClose={dismiss} heading={heading} />
      <PanelBody heading={heading}>
        {props.children}
      </PanelBody>
      <PanelFooter {...props} />
    </aside>
  )
}

function SheetPanel(props: FormProps) {
  const { onClose, returnFocus, handedOff, heldBack } = props
  const heading = useRef<HTMLHeadingElement>(null)
  const swipe = useRef<{ id: number; y: number } | null>(null)
  // How it was closed, for focus as it goes, which the dialog gives back once it has gone
  const closedBy = useRef<ClosedBy | null>(null)
  // A dialog has focus as it closes, whichever way
  const closeBy = (by: ClosedBy) => {
    closedBy.current = by
    onClose(by, true)
  }

  // Drawn, the page's record goes; going, it had focus, as a dialog always has it: kept for the page, in case it's only
  // held back
  useLayoutEffect(() => {
    const held = heldBack
    held.current = null
    return () => {
      held.current = true
    }
  }, [heldBack])

  // Touch only: a mouse drag over the header selects its words
  const onPointerDown = (e: ReactPointerEvent) => {
    swipe.current = e.pointerType === 'mouse' ? null : { id: e.pointerId, y: e.clientY }
  }
  const onPointerUp = (e: ReactPointerEvent) => {
    const start = swipe.current
    swipe.current = null
    if (start && start.id === e.pointerId && e.clientY - start.y > SWIPE_CLOSE_PX) closeBy('pointer')
  }

  return (
    // Escape is taken below: the dialog closes itself otherwise only for a pointer down on the page dimmed behind it
    <RadixDialog.Root open onOpenChange={open => !open && closeBy('pointer')}>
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
            closeBy('escape')
          }}
          onOpenAutoFocus={e => {
            e.preventDefault()
            heading.current?.focus()
          }}
          onCloseAutoFocus={e => {
            e.preventDefault()
            // Back on the chart, unless the chat opening closed it: focus is in its question box. The dialog gives focus
            // back a moment after it has gone: anything that has placed focus since keeps it, the docked panel's heading
            // as the window widened past where it docks, or the page paying a close's focus to its chart
            const focused = document.activeElement
            if (focused != null && focused !== document.body) return
            if (!handedOff.current) focusBack(returnFocus(), closedBy.current)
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
            <PanelHeader {...props} onClose={closeBy} heading={heading} sheet />
          </div>
          <PanelBody heading={heading}>{props.children}</PanelBody>
          <SheetFooter {...props} />
        </RadixDialog.Content>
      </RadixDialog.Portal>
    </RadixDialog.Root>
  )
}

// aria-disabled, not disabled, where the selection can't go further: a disabled button would drop keyboard focus
// to the page as Later reached the last bucket. Off, its border, fill and chevron are on a face inside it, which is what
// fades (OFF_FACE, as Button's): the ring on the button stays whole. The button keeps its border's and chevron's colours
const STEP =
  'grid h-control w-control flex-none place-items-center rounded-lg border-line text-text-3 ' +
  'focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent'
const STEP_BUTTON = `${STEP} border bg-surface transition-colors hover:bg-surface-2 hover:text-text`
const STEP_OFF = `${STEP} cursor-not-allowed`
const STEP_FACE = `grid h-full w-full place-items-center border border-line bg-surface ${OFF_FACE}`

/** What follows the heading's time, quieter than it: a range's length, "in progress". */
const AFTER_WHEN = 'text-[13px] font-normal text-text-3'

const CLOSE_BUTTON =
  'grid h-control w-control flex-none place-items-center rounded-lg text-text-3 hover:bg-surface-2 hover:text-text ' +
  'focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-0 focus-visible:outline-accent'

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
}: Omit<DrillPanelProps, 'onClose'> & { onClose: (by: ClosedBy) => void; heading: RefObject<HTMLHeadingElement>; sheet?: boolean }) {
  // Opening puts focus here: after Enter on the chart, the ring the app gives keyboard focus shows where it is. It
  // hugs the heading, 3 px under the eyebrow's last line: its 2 px fall in that gap, never across the eyebrow's
  // words. 2 px of padding each side, which the margin takes back, keep it as far off the heading's words at the sides
  // as before; above and below them it's 2 px nearer. Without the ring (a pointer's open), Tailwind's focus:outline-none:
  // forced colours outline it while it has focus, and nothing while it hasn't (UX, R9 answers 3). Its id names the
  // sections' scroller while that's a Tab stop (PanelBody); the sheet's is the dialog's own, for its title
  const id = useId()
  const title = (
    <h2
      ref={heading}
      // Not even undefined for the sheet: the dialog's title gives it its own
      {...(sheet ? {} : { id })}
      tabIndex={-1}
      className={cn(
        '-mx-0.5 mt-[3px] break-words rounded-token-sm px-0.5 text-base font-semibold text-text focus:outline-none',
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
      <button type="button" aria-label={CLOSE} title={CLOSE} onClick={e => onClose(clickedBy(e))} className={CLOSE_BUTTON}>
        <X size={16} aria-hidden="true" />
      </button>
    </div>
  )
}

/** Earlier or Later: off where the selection can't go, and still focusable there. */
function StepButton({ label, onStep, children }: { label: string; onStep?: () => void; children: ReactNode }) {
  return (
    <button type="button" aria-label={label} title={label} aria-disabled={!onStep || undefined} onClick={onStep} className={onStep ? STEP_BUTTON : STEP_OFF}>
      {onStep ? children : <span className={STEP_FACE}>{children}</span>}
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

/** What a person can Tab to: a control, or anything with a tabindex, which counts once it's 0 or more. */
const TAB_STOPS = 'a[href], area[href], button, input, select, textarea, iframe, summary, [tabindex], [contenteditable]'

/** Whether `el` holds anything a person can Tab to: a control that isn't disabled, or a tabindex of 0 or more. */
function holdsTabStop(el: HTMLElement): boolean {
  return Array.from(el.querySelectorAll<HTMLElement>(TAB_STOPS)).some(
    c => c.tabIndex >= 0 && !(c as HTMLElement & { disabled?: boolean }).disabled && !c.closest('[inert]'),
  )
}

/**
 * Whether the sections' scroller is a Tab stop now, and the id of what names it then (the panel's heading): only while it
 * scrolls, its sections taller than its box, with nothing in them a person can Tab to (long agents' and What changed
 * rows, and no request links). Chromium applies that rule to a scroller itself; Firefox makes one with no tabindex a Tab
 * stop whatever it holds, and WebKit never does. Made explicit, every engine gets it, and the tabIndex -1 the scroller
 * has otherwise (PanelBody) doesn't take the stop away (UX, R9 answers 1). Never while it doesn't scroll, or while it holds a control, the way in that's there already (Principle 5). Read
 * again as its size or its content changes, not only as it's drawn: the sections' reads coming in, a row wrapping as
 * the window narrows.
 */
function useScrollerTabStop(scroller: RefObject<HTMLElement>, heading: RefObject<HTMLElement>): string | null {
  const [named, setNamed] = useState<string | null>(null)
  useLayoutEffect(() => {
    const el = scroller.current
    if (!el) return
    const read = () => setNamed(el.scrollHeight > el.clientHeight && !holdsTabStop(el) ? (heading.current?.id ?? '') : null)
    read()
    // Its own box, and each section's: a section's rows wrapping, or its height changing as nothing in the page moves
    const sizes = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(read)
    const watchSizes = () => {
      if (!sizes) return
      sizes.disconnect()
      sizes.observe(el)
      for (const child of Array.from(el.children)) sizes.observe(child)
    }
    watchSizes()
    // What it holds: rows and links coming in or going, a control turned on or off. Not its own tabindex, which this sets
    const content =
      typeof MutationObserver === 'undefined'
        ? null
        : new MutationObserver(records => {
            if (records.every(r => r.type === 'attributes' && r.target === el)) return
            watchSizes()
            read()
          })
    content?.observe(el, { childList: true, subtree: true, characterData: true, attributes: true, attributeFilter: ['href', 'tabindex', 'disabled', 'contenteditable', 'inert'] })
    return () => {
      sizes?.disconnect()
      content?.disconnect()
    }
  }, [scroller, heading])
  return named
}

/**
 * The scroller's ring while it's a Tab stop: the design system's, 2 px of the accent, drawn 2 px inside its edges, as
 * the request rows in it have theirs: the scroller's edges are the panel's and, on the right, the window's, where a ring
 * outside them would be cut off.
 */
const SCROLLER_RING = 'focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-[-2px] focus-visible:outline-accent'

/**
 * The sections, which scroll. While they scroll with nothing in them a person can Tab to, the scroller is a Tab stop of
 * its own, so the keys reach what's below: tabIndex 0, a group named by the panel's heading, with the design system's
 * ring after a key (useScrollerTabStop). Otherwise tabIndex -1, docked and as a sheet alike: never a Tab stop and never
 * the ring, as for the panel. With no tabindex, Firefox makes a scroller a Tab stop of its own even with links in it, a
 * stop with no name before the first of them (UX, R9 answers 1: never while it holds a control). A click on their plain
 * text puts focus here, in the panel, as a click on the rest of the docked panel puts focus on the panel itself, and the
 * keys that scroll (Page Down, the arrows, Space, End) then scroll the sections, not the page behind the panel. As for
 * the panel, the toasts give focus back here as Escape leaves them, so it has Tailwind's focus:outline-none, which forced
 * colours draw while it has focus, and nothing while it hasn't (UX, R9 answers 3)
 */
function PanelBody({ heading, children }: { heading: RefObject<HTMLElement>; children?: ReactNode }) {
  const scroller = useRef<HTMLDivElement>(null)
  const named = useScrollerTabStop(scroller, heading)
  const stop = named != null
  return (
    <div
      ref={scroller}
      {...(stop ? { tabIndex: 0, role: 'group', 'aria-labelledby': named || undefined } : { tabIndex: -1 })}
      className={cn('min-h-0 flex-1 overflow-y-auto overscroll-contain focus:outline-none', stop && SCROLLER_RING)}
    >
      {children}
    </div>
  )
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
