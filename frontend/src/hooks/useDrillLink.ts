import { useCallback, useContext, useLayoutEffect, useMemo, useSyncExternalStore } from 'react'
import {
  UNSAFE_NavigationContext as NavigationContext,
  matchPath,
  useLocation,
  useNavigate,
  type Location,
  type NavigateFunction,
  type Navigator,
} from 'react-router-dom'
import { useLinkedRightPanel } from '@/contexts/ChatPanelContext'
import { useHistoryEntry, withParams } from '@/hooks/useHistoryEntry'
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
const shuts = new WeakMap<Navigator, { shut: Shut | null; listeners: Set<() => void> }>()

function shutsOf(navigator: Navigator) {
  let kept = shuts.get(navigator)
  if (kept == null) {
    kept = { shut: null, listeners: new Set() }
    shuts.set(navigator, kept)
  }
  return kept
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
 * until it draws another (the close landing). Forward to that entry later is a new location, and opens it. One
 * record for the history, kept beside the drill's URL moves, so the panel reads it shut whichever closed it: its own X,
 * or the URL's hold before the page had it (useDrillLink).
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
  const write = useCallback(
    (next: Shut) => {
      kept.shut = next
      for (const listener of kept.listeners) listener()
    },
    [kept],
  )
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

/**
 * The right edge for a chart's drill-down the URL names on one of `pages` (an SLO's page, from the route table), held
 * by the app from the URL alone, so from the first paint of a link, a reload, Back or Forward to one: while the page's
 * code or its SLO's own read is on its way, the router hasn't drawn the page yet, or the page shows no chart. Opening the
 * chat then closes the drill as its X would, on the history entry the browser is on (closeOn), and shuts it there
 * (useDrillShut), so the page coming in before the router has drawn that close opens no panel. Once the page has the
 * panel open, useDrillState holds the edge instead, until the browser goes on to another page's entry, which its close
 * says; a page that isn't in `pages` keeps its URL as it is.
 */
export function useDrillLink(pages: readonly string[]): void {
  const navigate = useNavigate()
  const { entry, move, back } = useHistoryEntry()
  const { shutOn } = useDrillShut()
  const names = useCallback(
    (at: Location) => urlTakesRightEdge(at.search) && pages.some(page => matchPath(page, at.pathname) != null),
    [pages],
  )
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
}
