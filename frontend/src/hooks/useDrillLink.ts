import { useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useSyncExternalStore } from 'react'
import {
  UNSAFE_NavigationContext as NavigationContext,
  useLocation,
  useNavigate,
  type Location,
  type NavigateFunction,
  type Navigator,
} from 'react-router-dom'
import { useLinkedRightPanel } from '@/contexts/ChatPanelContext'
import { entryOf, onLanding, useHistoryEntry, withParams } from '@/hooks/useHistoryEntry'
import { urlTakesRightEdge, withoutRightEdge } from '@/lib/right-edge'

/** The history entry a panel opened on, so closing it can go back to the one before. */
export const OPENED = 'drillOpened'

function openedHere(state: unknown): boolean {
  return typeof state === 'object' && state != null && (state as Record<string, unknown>)[OPENED] === true
}

/** The panel out of that entry, in place, its state kept. */
export function takeOut(navigate: NavigateFunction, now: Location): void {
  navigate(withParams(now, withoutRightEdge(new URLSearchParams(now.search))), { replace: true, state: now.state })
}

/**
 * Closes the panel that entry names as its X does. The panel's own entry, moved or not: back to the one before. Any
 * other keeps its place, without the panel, as for a panel a link opened, and the range the top bar moved it to: never
 * back past an entry the panel didn't push.
 */
export function closeOn(now: Location, back: () => void, navigate: NavigateFunction): void {
  if (openedHere(now.state)) back()
  else takeOut(navigate, now)
}

/**
 * The last close of a drill-down, by the history it closed in: `at`, the location the router had drawn as it closed,
 * and `going`, the key of the entry it was made on when the router had still to draw that one (a move on its way).
 */
interface Shut {
  at: Location
  going: string | null
}
/**
 * The record, and while it has `going`: whether the history has landed off that entry since (the close's own Back),
 * and how to stop listening for it to land.
 */
interface Kept {
  shut: Shut | null
  listeners: Set<() => void>
  left: boolean
  stop: (() => void) | null
}
const shuts = new WeakMap<Navigator, Kept>()

function shutsOf(navigator: Navigator): Kept {
  let kept = shuts.get(navigator)
  if (kept == null) {
    kept = { shut: null, listeners: new Set(), left: false, stop: null }
    shuts.set(navigator, kept)
  }
  return kept
}

function record(navigator: Navigator, kept: Kept, next: Shut): void {
  if (next.going !== kept.shut?.going) {
    kept.stop?.()
    kept.left = false
    kept.stop = next.going == null ? null : onLanding(() => landing(navigator, kept))
  }
  kept.shut = next
  for (const listener of kept.listeners) listener()
}

// The history landing: first off the entry the close was made on (its own Back), and then once more, anywhere (Forward
// to that entry again, or on), which ends it whether or not the router has drawn anything since. Before then, a draw of
// that entry is the router catching up with the close
function landing(navigator: Navigator, kept: Kept): void {
  const last = kept.shut
  const on = entryOf(navigator)
  if (last?.going == null || on == null) return
  if (kept.left) record(navigator, kept, { at: last.at, going: null })
  else if (on.key !== last.going) kept.left = true
}

export interface DrillShut {
  /** Whether a close has shut the drill on the location the router has drawn. */
  shut: boolean
  /**
   * Shuts the drill as a close is made on `on`, the history entry the browser is on, or as one is made on the location
   * drawn only (null: that entry is another page's, its drill not this close's).
   */
  shutOn: (on: Location | null) => void
}

/**
 * A drill-down closed, its move on the URL not drawn yet: in a browser Back lands a moment later, and the router draws
 * each move in a transition after that, so for a moment the location it has drawn still names the panel. Whatever
 * renders then (the chat opening over it, the page's code or its SLO's own read coming in) has the panel shut, on the
 * location it closed on, and on each the router draws for the entry it was made on when that one was still to be drawn,
 * until it draws another (the close landing), or the history has landed once more after the close's own Back. The
 * router may never draw that entry at all: Back landing first, it hands back the location it had drawn, and nothing
 * renders. Forward to that entry later is a new location, and opens it. One record for the history, kept beside the
 * drill's URL moves, so the panel reads it shut whichever closed it: its own X, or the URL's hold before the page had
 * it (useDrillLink).
 */
export function useDrillShut(): DrillShut {
  const { navigator } = useContext(NavigationContext)
  const drawn = useLocation()
  const kept = useMemo(() => shutsOf(navigator), [navigator])
  const subscribe = useCallback(
    (listener: () => void) => {
      kept.listeners.add(listener)
      return () => void kept.listeners.delete(listener)
    },
    [kept],
  )
  const shut = useSyncExternalStore(subscribe, () => kept.shut)
  const write = useCallback((next: Shut) => record(navigator, kept, next), [navigator, kept])
  // Drawing the entry it was going to, the router has it shut there as on the location it closed on; drawing any
  // other, the close has landed
  useLayoutEffect(() => {
    const last = kept.shut
    if (last?.going == null || drawn === last.at) return
    write(drawn.key === last.going ? { at: drawn, going: last.going } : { at: last.at, going: null })
  }, [kept, drawn, write])
  const shutOn = useCallback(
    (on: Location | null) => write({ at: drawn, going: on != null && on.key !== drawn.key ? on.key : null }),
    [drawn, write],
  )
  return useMemo(
    () => ({ shut: shut != null && (shut.at === drawn || shut.going === drawn.key), shutOn }),
    [shut, drawn, shutOn],
  )
}

/** Per history: the URL's hold's close (useDrillLink), for a page's close that leaves the drill to it (useLinkedDrillClose). */
const holds = new WeakMap<Navigator, { close: (() => boolean) | null }>()

function holdOf(navigator: Navigator): { close: (() => boolean) | null } {
  let hold = holds.get(navigator)
  if (hold == null) {
    hold = { close: null }
    holds.set(navigator, hold)
  }
  return hold
}

/**
 * The URL's hold's close (useDrillLink), for a page whose own close leaves the drill to the URL: the browser gone on to
 * another page's entry (a link, Back or Forward to another SLO's drill-down) that the router has still to draw. It
 * closes the drill that entry names as its X will once drawn, on that entry (closeOn), and shuts it there, so its page
 * coming in opens no panel. False where that entry names none, or the app holds none.
 */
export function useLinkedDrillClose(): () => boolean {
  const { navigator } = useContext(NavigationContext)
  return useCallback(() => holdOf(navigator).close?.() ?? false, [navigator])
}

/** Per history: the close a page gives Escape while it has the drill and hasn't drawn its panel (useHeldDrillEscape). */
const heldEscapes = new WeakMap<Navigator, { close: (() => boolean) | null }>()

function heldEscapeOf(navigator: Navigator): { close: (() => boolean) | null } {
  let held = heldEscapes.get(navigator)
  if (held == null) {
    held = { close: null }
    heldEscapes.set(navigator, held)
  }
  return held
}

/**
 * For a page that has the drill-down the URL names and hasn't drawn its panel (its chart's figures on their way, or
 * its chart's read failed): `close` is Escape's close then, which the URL's hold, taking the key with no panel drawn to
 * take it (useDrillLink), calls in place of its own. It should close the drill as the hold would, as its X does, and
 * say whether it closed one: the page adds what the URL can't know, where focus goes. Null while the page holds none back.
 */
export function useHeldDrillEscape(close: (() => boolean) | null): void {
  const { navigator } = useContext(NavigationContext)
  const latest = useRef(close)
  useLayoutEffect(() => {
    latest.current = close
  })
  const holding = close != null
  useLayoutEffect(() => {
    if (!holding) return
    const held = heldEscapeOf(navigator)
    const closeHere = () => latest.current?.() ?? false
    held.close = closeHere
    return () => {
      if (held.close === closeHere) held.close = null
    }
  }, [navigator, holding])
}

/**
 * The right edge for a chart's drill-down the URL names on one of `pages` (an SLO's page, from the route table), held
 * by the app from the URL alone, so from the first paint of a link, a reload, Back or Forward to one: while the page's
 * code or its SLO's own read is on its way, the router hasn't drawn the page yet, or the page shows no chart. Opening the
 * chat then closes the drill as its X would, on the history entry the browser is on (closeOn), and shuts it there
 * (useDrillShut), so the page coming in before the router has drawn that close opens no panel. Once the page has the
 * panel open, useDrillState holds the edge instead, until the browser goes on to another page's entry, which its close
 * says; a page that isn't in `pages` keeps its URL as it is.
 *
 * Escape closes it the same way whenever its page hasn't drawn the panel: in each of those windows, while the page
 * holds the panel back with the URL still naming it (its chart's figures on their way after the top bar's range has
 * moved, or as a link to it loads), and on a page that's in but can't show it (a chart it doesn't have, a drill= it
 * can't read, its chart's read failed), as the chat's ways do there. Where the page has the drill and holds the panel
 * back, it closes it with the page's own close for Escape (useHeldDrillEscape). Drawn, the panel takes the key itself,
 * and with the browser gone on to another page's entry, its page's close leaves that entry's drill to this one
 * (useLinkedDrillClose).
 */
export function useDrillLink(pages: readonly string[]): void {
  const navigate = useNavigate()
  const { entry, move, back } = useHistoryEntry()
  const { shutOn } = useDrillShut()
  const names = useCallback((at: Location) => urlTakesRightEdge(at, pages), [pages])
  const close = useCallback(() => {
    const at = entry()
    if (!names(at)) return false
    shutOn(at)
    // Made on the entry Back lands on, when one is on its way: gone from there, there's nothing more to close
    move(now => {
      if (names(now)) closeOn(now, back, navigate)
    })
    return true
  }, [names, entry, shutOn, move, back, navigate])
  useLinkedRightPanel(close)
  const latest = useRef(close)
  useLayoutEffect(() => {
    latest.current = close
  })
  // And for a page whose own close leaves the drill to the URL (useLinkedDrillClose)
  const { navigator } = useContext(NavigationContext)
  useLayoutEffect(() => {
    const hold = holdOf(navigator)
    const closeHere = () => latest.current()
    hold.close = closeHere
    return () => {
      if (hold.close === closeHere) hold.close = null
    }
  }, [navigator])

  // The key last of all, after every listener on the page: one added for each Escape as it sets out (the window's
  // capture), to the window's own as it comes back, which runs after the window's others, those added since this one
  // too. What takes it before marks it taken (defaultPrevented), and is left it: the panel drawn (its listener on the
  // document, or the sheet's dialog), an open menu or popover, the command palette, the toasts with focus in them, a key
  // the chat takes with focus in it. So is an IME composing text, whose key it is: WebKit's says so by its keyCode
  // alone (229), the composition already ended as the key comes, as the chat's own Escape reads it. A page holding its
  // panel back closes it with its own close for Escape, if it gives one (useHeldDrillEscape)
  useEffect(() => {
    const held = heldEscapeOf(navigator)
    const onEscape = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return
      // For this key alone: a key stopped on its way never comes back, and the next one takes it away
      const last = (back: Event) => {
        window.removeEventListener('keydown', last)
        if (back !== e || e.defaultPrevented || e.isComposing || e.keyCode === 229) return
        if ((held.close ?? latest.current)()) e.preventDefault()
      }
      window.addEventListener('keydown', last)
    }
    window.addEventListener('keydown', onEscape, true)
    return () => window.removeEventListener('keydown', onEscape, true)
  }, [navigator])
}
