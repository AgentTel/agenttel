import { useCallback, useContext, useLayoutEffect, useMemo } from 'react'
import {
  UNSAFE_NavigationContext as NavigationContext,
  useLocation,
  useNavigate,
  type Location,
  type Navigator,
  type To,
} from 'react-router-dom'

/**
 * A Back asked for with `back` that the browser hasn't landed yet, by the history it moves in: the key of the entry it
 * leaves, the moves made meanwhile, in order, waiting for it, and how to stop listening for it to land.
 */
const backs = new WeakMap<Navigator, { from: string; waiting: (() => void)[]; stop: () => void }>()

/** That entry with `params` for its URL's parameters: where a move built on it goes. */
export function withParams(entry: Location, params: URLSearchParams): To {
  return { pathname: entry.pathname, search: params.toString(), hash: entry.hash }
}

/** The history entry the browser is on, as the router's navigator has it, if it does (see useHistoryEntry). */
export function entryOf(navigator: Navigator): Location | undefined {
  return (navigator as { location?: Location }).location
}

/**
 * Calls `run` each time the browser lands on a history entry, Back or Forward: the window's popstate. It comes before
 * the router draws where it landed, and with no draw at all when the router has that place drawn already: a Back that
 * lands before the router has drawn the entry it leaves (Forward landed on it while the page's code was on its way)
 * hands back the location drawn as it was, and nothing renders. In the app's tests, a router whose Back and Forward
 * land a moment later lands them with a popstate too (SlowBackRouter with `landsIn`); MemoryRouter's land inside the
 * call, with none. Returns how to stop.
 */
export function onLanding(run: () => void): () => void {
  window.addEventListener('popstate', run)
  return () => window.removeEventListener('popstate', run)
}

/** Once the browser is on another entry than the one a Back on its way leaves, it has landed: the moves that waited for it. */
function landedOn(navigator: Navigator, entry: Location): void {
  const going = backs.get(navigator)
  if (going == null || entry.key === going.from) return
  backs.delete(navigator)
  going.stop()
  for (const run of going.waiting) run()
}

export interface HistoryEntry {
  /** The history entry the browser is on. */
  entry: () => Location
  /**
   * Makes the move `build` builds on the history entry the browser is on, which it's given: at once, or, while a Back
   * asked for with `back` is still to land, once it has, on the entry it lands on.
   */
  move: (build: (entry: Location) => void) => void
  /** Back one entry. The moves made meanwhile wait for it to land. */
  back: () => void
}

/**
 * What every move built on the URL starts from (the top bar's range, a drill-down's moves): the history entry the
 * browser is on, not the location the router has drawn. The router draws each move in a transition, so for a moment
 * after one (the top bar's range, Later, a link, Back landing) the location it has drawn is still the entry before, and
 * a move built on that would write it back over the one on its way. Its navigator is the history it moves with, which
 * has the entry itself: in every router the app and its tests use, though the Navigator type leaves it out. With one
 * that has none, the location drawn.
 *
 * Back lands a moment after it's asked for, too, and a move made before then would be built on the entry it leaves and
 * taken off again as it landed: the moves made meanwhile wait for it, and are made on the entry it lands on, as they
 * would be a moment later. It has landed as soon as the browser is off that entry, which the history says as it lands
 * (onLanding), whether or not the router ever draws anything for it.
 */
export function useHistoryEntry(): HistoryEntry {
  const { navigator } = useContext(NavigationContext)
  const drawn = useLocation()
  const navigate = useNavigate()
  const entry = useCallback(() => entryOf(navigator) ?? drawn, [navigator, drawn])

  // Once the Back has landed, the moves that waited for it, each on the entry the one before it left
  const landed = useCallback(() => landedOn(navigator, entry()), [navigator, entry])

  const move = useCallback(
    (build: (entry: Location) => void) => {
      landed()
      const going = backs.get(navigator)
      if (going) going.waiting.push(() => build(entry()))
      else build(entry())
    },
    [navigator, entry, landed],
  )

  const back = useCallback(() => {
    landed()
    if (!backs.has(navigator)) {
      const stop = onLanding(() => {
        const on = entryOf(navigator)
        if (on != null) landedOn(navigator, on)
      })
      backs.set(navigator, { from: entry().key, waiting: [], stop })
    }
    navigate(-1)
    // A history that lands inside the call (MemoryRouter's) has nothing to wait for
    landed()
  }, [navigator, entry, navigate, landed])

  // Or as the router draws where it landed, with no move made since
  useLayoutEffect(landed, [landed])

  return useMemo(() => ({ entry, move, back }), [entry, move, back])
}
