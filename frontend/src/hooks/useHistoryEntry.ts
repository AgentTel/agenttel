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
 * leaves, and the moves made meanwhile, in order, waiting for it.
 */
const backs = new WeakMap<Navigator, { from: string; waiting: (() => void)[] }>()

/** That entry with `params` for its URL's parameters: where a move built on it goes. */
export function withParams(entry: Location, params: URLSearchParams): To {
  return { pathname: entry.pathname, search: params.toString(), hash: entry.hash }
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
 * would be a moment later.
 */
export function useHistoryEntry(): HistoryEntry {
  const { navigator } = useContext(NavigationContext)
  const drawn = useLocation()
  const navigate = useNavigate()
  const entry = useCallback(() => (navigator as { location?: Location }).location ?? drawn, [navigator, drawn])

  // Once the Back has landed, the moves that waited for it, each on the entry the one before it left
  const landed = useCallback(() => {
    const going = backs.get(navigator)
    if (going == null || entry().key === going.from) return
    backs.delete(navigator)
    for (const run of going.waiting) run()
  }, [navigator, entry])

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
    if (!backs.has(navigator)) backs.set(navigator, { from: entry().key, waiting: [] })
    navigate(-1)
    // A history that lands inside the call (MemoryRouter's) has nothing to wait for
    landed()
  }, [navigator, entry, navigate, landed])

  // Or as the router draws where it landed, with no move made since
  useLayoutEffect(landed, [landed])

  return useMemo(() => ({ entry, move, back }), [entry, move, back])
}
