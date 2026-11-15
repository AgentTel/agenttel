import { useCallback, useMemo, useRef, useState } from 'react'
import { useLocation, useNavigate, useSearchParams, type Location, type NavigateOptions } from 'react-router-dom'
import { drillLink, readDrill, writeDrill, type DrillSelection } from '@/lib/drill'
import { toParam } from '@/lib/time-range'

/** The history entry a panel opened on, so closing it can go back to the one before. */
const OPENED = 'drillOpened'

function openedHere(state: unknown): boolean {
  return typeof state === 'object' && state != null && (state as Record<string, unknown>)[OPENED] === true
}

export interface DrillState {
  /** The panel open on one of this page's charts, or null. */
  drill: DrillSelection | null
  /** Opens a chart's panel on [from, to), or moves the open one there. */
  show: (chart: string, from: number, to: number) => void
  /**
   * Closes the panel, at once: as Back does, when the panel opened here. Once it's closed, again does nothing. A move
   * on its way (Later, another bar) goes with it, and a Zoom page to this on its way closes it already.
   */
  close: () => void
  /** Takes a drill the page can't show out of the URL, in place: a link to buckets its chart doesn't have. */
  drop: () => void
  /**
   * Sets the page's range to [from, to) and closes the panel: an end past now is cut to now, to the second. The range
   * is written as the time control writes one (toParam: "2026-11-12T14:15:00Z"). False when that leaves nothing to
   * zoom to (the selection starts at now): the URL and the panel stay as they are.
   */
  zoom: (from: number, to: number) => boolean
  /** The link to the page as it is, its range pinned as the chart read it at `chartNow`. */
  link: (page: { from: string; to: string }, chartNow: Date) => string
}

/**
 * A chart's drill-down panel, kept in the URL next to the page's range (?drill=errors&dfrom=…&dto=…), so
 * Back closes it and a link opens it. `charts` are the charts on this page that have a panel; a URL
 * naming another opens nothing. Opening adds a history entry; moving the panel replaces it.
 */
export function useDrillState(charts: readonly string[]): DrillState {
  const [params, setParams] = useSearchParams()
  const location = useLocation()
  const navigate = useNavigate()
  // Where this hook last sent the page, and from which location. The router draws a move in a transition too, so while
  // the location is still that one the page is on its way there: to another bucket (Later, another bar, a link snapped
  // to whole buckets), or out of the panel (Zoom page to this)
  const sent = useRef<{ from: Location; search: string } | null>(null)
  // Closed, and the URL not there yet: in a browser Back lands a moment later, and the router draws the page in a
  // transition after that. While the location is the one it closed on (the router's object for it, a new one each time
  // it moves, Forward to the same entry too), the panel is shut: it goes in the same render as what closed it (the chat
  // opening over it), and a second close (Esc, the chat) goes back no second entry. `going` is where the page was on its
  // way to as it closed, the same panel closed: shut there too, on each location the router draws with it, until it
  // draws another (Back landing). Forward to it later is a new location, and opens it
  const [closed, setClosed] = useState<{ at: Location; going: string | null } | null>(null)
  const search = params.toString()
  if (closed?.going != null && location !== closed.at) {
    setClosed(search === closed.going ? { at: location, going: closed.going } : { at: closed.at, going: null })
  }
  const shut = closed != null && (closed.at === location || closed.going === search)
  const read = shut ? null : readDrill(params)
  const chart = read && charts.includes(read.chart) ? read.chart : null
  const from = read?.from
  const to = read?.to
  const drill = useMemo(
    () => (chart != null && from != null && to != null ? { chart, from, to } : null),
    [chart, from, to],
  )
  const open = drill != null
  const state: unknown = location.state

  const send = useCallback(
    (write: (p: URLSearchParams) => URLSearchParams, options?: NavigateOptions) =>
      setParams(p => {
        const next = write(p)
        sent.current = { from: location, search: next.toString() }
        return next
      }, options),
    [setParams, location],
  )

  const show = useCallback(
    (next: string, nextFrom: number, nextTo: number) => {
      send(
        p => writeDrill(p, { chart: next, from: nextFrom, to: nextTo }),
        open ? { replace: true, state } : { state: { [OPENED]: true } },
      )
    },
    [send, open, state],
  )

  const close = useCallback(() => {
    if (!open) return
    const going = sent.current?.from === location ? sent.current.search : null
    setClosed({ at: location, going })
    // On its way out of the panel already (Zoom page to this): that closes it, and going back would undo it
    if (going != null && readDrill(new URLSearchParams(going)) == null) return
    if (openedHere(state)) navigate(-1)
    else send(p => writeDrill(p, null), { replace: true, state })
  }, [open, location, state, navigate, send])

  const drop = useCallback(() => {
    if (open) send(p => writeDrill(p, null), { replace: true, state })
  }, [open, state, send])

  const zoom = useCallback(
    (zoomFrom: number, zoomTo: number) => {
      // To the second, as the time control writes a range
      const until = Math.floor(Math.min(zoomTo, Date.now()) / 1000) * 1000
      if (until <= zoomFrom) return false
      send(p => {
        p.set('from', toParam(new Date(zoomFrom)))
        p.set('to', toParam(new Date(until)))
        return writeDrill(p, null)
      })
      return true
    },
    [send],
  )

  const link = useCallback(
    (page: { from: string; to: string }, chartNow: Date) =>
      drillLink(window.location.origin, location.pathname, params, page, chartNow),
    [location.pathname, params],
  )

  return useMemo(() => ({ drill, show, close, drop, zoom, link }), [drill, show, close, drop, zoom, link])
}
