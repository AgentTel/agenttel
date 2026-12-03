import { useCallback, useLayoutEffect, useMemo, useRef } from 'react'
import { useLocation, useNavigate, useSearchParams, type Location } from 'react-router-dom'
import { useRightPanel } from '@/contexts/ChatPanelContext'
import { OPENED, closeOn, takeOut, useDrillShut } from '@/hooks/useDrillLink'
import { useHistoryEntry, withParams } from '@/hooks/useHistoryEntry'
import { drillLink, readDrill, writeDrill, type DrillSelection } from '@/lib/drill'
import { toParam } from '@/lib/time-range'

/**
 * The parameters of the history entry the browser is on, which each of the panel's moves starts from, changing only
 * the panel's part of it (and the range, to zoom), while it's still the page drawn at `drawn`. Null when it's another
 * page's (a link to one on its way): the page goes there, and its panel with it.
 */
function paramsHere(entry: Location, drawn: Location): URLSearchParams | null {
  return entry.pathname === drawn.pathname ? new URLSearchParams(entry.search) : null
}

export interface DrillState {
  /** The panel open on one of this page's charts, or null. */
  drill: DrillSelection | null
  /**
   * Opens a chart's panel on [from, to), or moves the open one there, on the entry the browser is on (the top bar's
   * range on its way kept). A move of a panel on its way out (Back landing, Zoom page to this) goes with it.
   */
  show: (chart: string, from: number, to: number) => void
  /**
   * Closes the panel, at once, on the entry the browser is on: as Back does, when that's the entry the panel opened on;
   * in place, when it's any other (a link opened the panel, or the top bar's range moved on with it). Once it's closed,
   * again does nothing. A move on its way (Later, another bar, a range) goes with it, and a Zoom page to this on its
   * way closes it already. False when that entry is another page's (a link, Back or Forward to it, still to be drawn):
   * the panel goes with this page, and a drill-down that entry names is the URL's to close (useDrillLink).
   */
  close: () => boolean
  /** Takes a drill the page can't show out of the URL, in place: a link to buckets its chart doesn't have. */
  drop: () => void
  /**
   * Sets the page's range to [from, to) and closes the panel: an end past now is cut to now, to the second. The range
   * is written as the time control writes one (toParam: "2026-11-12T14:15:00Z"). False when that leaves nothing to
   * zoom to (the selection starts at now), or the page is on its way to another: the URL and the panel stay as they are.
   */
  zoom: (from: number, to: number) => boolean
  /** The link to the page as it is, its range pinned as the chart read it at `chartNow`. */
  link: (page: { from: string; to: string }, chartNow: Date) => string
  /** True once the chat has closed the panel, opening in its place, until it opens again: focus is the chat's. */
  handedOff: { readonly current: boolean }
}

/**
 * A chart's drill-down panel, kept in the URL next to the page's range (?drill=errors&dfrom=…&dto=…), so
 * Back closes it and a link opens it. `charts` are the charts on this page that have a panel; a URL
 * naming another opens nothing. Opening adds a history entry; moving the panel replaces it. Each move
 * is built on the history entry the browser is on (useHistoryEntry). While the URL has the panel it
 * holds the window's right edge, drawn or not yet (its chart's figures on their way): it closes the
 * chat, and the chat opening closes it. Until this has it, as the page and its SLO load, the app holds
 * the edge from the URL (useDrillLink), and a close of the hold's shuts the panel here as this one's
 * own close does (useDrillShut). `chartElement` finds a chart by its name in the URL, as the panel's X sends
 * focus back to it: the chat that opens in the panel's place sends focus there as it closes, when what
 * opened the chat was in the panel or isn't known (useRightPanel's returnTarget).
 */
export function useDrillState(
  charts: readonly string[],
  chartElement?: (chart: string) => HTMLElement | null,
): DrillState {
  const [params] = useSearchParams()
  const location = useLocation()
  const navigate = useNavigate()
  const { entry, move, back } = useHistoryEntry()
  // Closed, and the URL not there yet (Back to land, a move to be drawn): the panel is shut (useDrillShut). It goes in
  // the same render as what closed it (the chat opening over it), and a second close (Esc, the chat) goes back no second
  // entry. The URL's hold shuts it the same way, so the page coming in on a location it has closed opens no panel
  const { shut, shutOn } = useDrillShut()
  const read = shut ? null : readDrill(params)
  const chart = read && charts.includes(read.chart) ? read.chart : null
  const from = read?.from
  const to = read?.to
  const drill = useMemo(
    () => (chart != null && from != null && to != null ? { chart, from, to } : null),
    [chart, from, to],
  )
  const open = drill != null

  const show = useCallback(
    (next: string, nextFrom: number, nextTo: number) =>
      move(now => {
        const here = paramsHere(now, location)
        // The open panel moves on that entry, in place, whichever move put the browser there (the top bar's range kept):
        // not where there's no panel, on its way out of it (Back landing, Zoom page to this) or off the page (a link)
        if (here == null || (open && readDrill(here) == null)) return
        const there = withParams(now, writeDrill(here, { chart: next, from: nextFrom, to: nextTo }))
        if (open) navigate(there, { replace: true, state: now.state })
        else navigate(there, { state: { [OPENED]: true } })
      }),
    [move, location, open, navigate],
  )

  const close = useCallback(() => {
    if (!open) return true
    // On the entry the browser is on, whichever move put it there: this hook's own (Later, Zoom page to this) or any
    // other (the top bar's range, a link, Back landing), which the router may not have drawn yet
    const at = entry()
    const onPage = at.pathname === location.pathname
    // Shut on that entry too when the router has still to draw it (a move on its way): the same panel, closed. Not on
    // another page's, whose own drill isn't this one
    shutOn(onPage ? at : null)
    move(now => {
      const here = paramsHere(now, location)
      // No panel there: on its way out of it already (Zoom page to this, Back landing, a link), and going back would undo that
      if (here == null || readDrill(here) == null) return
      closeOn(now, back, navigate)
    })
    return onPage
  }, [open, entry, location, shutOn, move, back, navigate])

  const drop = useCallback(() => {
    if (!open) return
    move(now => {
      const here = paramsHere(now, location)
      if (here != null && readDrill(here) != null) takeOut(navigate, now)
    })
  }, [open, move, location, navigate])

  const zoom = useCallback(
    (zoomFrom: number, zoomTo: number) => {
      // To the second, as the time control writes a range
      const until = Math.floor(Math.min(zoomTo, Date.now()) / 1000) * 1000
      if (until <= zoomFrom || paramsHere(entry(), location) == null) return false
      move(now => {
        const here = paramsHere(now, location)
        if (here == null) return
        here.set('from', toParam(new Date(zoomFrom)))
        here.set('to', toParam(new Date(until)))
        navigate(withParams(now, writeDrill(here, null)))
      })
      return true
    },
    [entry, location, move, navigate],
  )

  const link = useCallback(
    (page: { from: string; to: string }, chartNow: Date) =>
      drillLink(window.location.origin, location.pathname, params, page, chartNow),
    [location.pathname, params],
  )

  // The chart of the panel open last, kept once it has closed: the chat that closed it is still to send focus back
  const lastChart = useRef<string | null>(null)
  useLayoutEffect(() => {
    if (drill != null) lastChart.current = drill.chart
  }, [drill])
  const returnTarget = useCallback(
    () => (lastChart.current != null ? chartElement?.(lastChart.current) ?? null : null),
    [chartElement],
  )

  // The right edge is the panel's while the URL has it, not only while it's drawn: after the top bar's range has moved,
  // the page holds it back until the chart's new figures are in, and the chat opened meanwhile would be closed again
  // as it came back
  const handedOff = useRightPanel(close, open, returnTarget)

  return useMemo(
    () => ({ drill, show, close, drop, zoom, link, handedOff }),
    [drill, show, close, drop, zoom, link, handedOff],
  )
}
