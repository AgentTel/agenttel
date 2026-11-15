import { useCallback, useMemo } from 'react'
import { useLocation, useNavigate, useSearchParams } from 'react-router-dom'
import { drillLink, drillTime, readDrill, writeDrill, type DrillSelection } from '@/lib/drill'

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
  /** Closes the panel: as Back does, when the panel opened here. */
  close: () => void
  /** Takes a drill the page can't show out of the URL, in place: a link to buckets its chart doesn't have. */
  drop: () => void
  /**
   * Sets the page's range to [from, to) and closes the panel: an end past now is cut to now, to the second. The range
   * is written in UTC, as the drill's own times are ("2026-11-12T14:15:00Z"). False when that leaves nothing to zoom
   * to (the selection starts at now): the URL and the panel stay as they are.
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
  const read = readDrill(params)
  const chart = read && charts.includes(read.chart) ? read.chart : null
  const from = read?.from
  const to = read?.to
  const drill = useMemo(
    () => (chart != null && from != null && to != null ? { chart, from, to } : null),
    [chart, from, to],
  )
  const open = drill != null
  const state: unknown = location.state

  const show = useCallback(
    (next: string, nextFrom: number, nextTo: number) => {
      setParams(
        p => writeDrill(p, { chart: next, from: nextFrom, to: nextTo }),
        open ? { replace: true, state } : { state: { [OPENED]: true } },
      )
    },
    [setParams, open, state],
  )

  const close = useCallback(() => {
    if (!open) return
    if (openedHere(state)) navigate(-1)
    else setParams(p => writeDrill(p, null), { replace: true, state })
  }, [open, state, navigate, setParams])

  const drop = useCallback(() => {
    if (open) setParams(p => writeDrill(p, null), { replace: true, state })
  }, [open, state, setParams])

  const zoom = useCallback(
    (zoomFrom: number, zoomTo: number) => {
      // To the second, as the time control writes a range; but in UTC, where its toParam writes this browser's offset
      const until = Math.floor(Math.min(zoomTo, Date.now()) / 1000) * 1000
      if (until <= zoomFrom) return false
      setParams(p => {
        p.set('from', drillTime(zoomFrom))
        p.set('to', drillTime(until))
        return writeDrill(p, null)
      })
      return true
    },
    [setParams],
  )

  const link = useCallback(
    (page: { from: string; to: string }, chartNow: Date) =>
      drillLink(window.location.origin, location.pathname, params, page, chartNow),
    [location.pathname, params],
  )

  return useMemo(() => ({ drill, show, close, drop, zoom, link }), [drill, show, close, drop, zoom, link])
}
