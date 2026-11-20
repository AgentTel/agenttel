/**
 * The window's right edge holds one panel at a time: the chat, or a panel a page keeps in its URL, so that a link, a
 * reload or Back opens it (a chart's drill-down, ?drill=errors). The URL's names for those panels live here: the
 * panel's state reads its own names from here, the chat reads them to start closed on a link to one, since the app
 * draws the chat before the code of the page that opens the panel is in, and the app holds the edge from them until
 * that page has the panel (useDrillLink).
 */
import { matchPath } from 'react-router-dom'

/** The URL's names for a chart's drill-down: the chart whose panel is open, and its buckets (?drill=errors&dfrom=…&dto=…). */
export const DRILL_PARAMS = { chart: 'drill', from: 'dfrom', to: 'dto' } as const

/**
 * Whether a URL gives the right edge to a panel other than the chat: it names one, on one of `pages`, the pages that
 * keep one in their URL (their paths, from the route table: DRILL_PAGES), whether or not the page can open it (a chart
 * it doesn't have, buckets outside its data, a read that fails). On any other page drill= means nothing.
 */
export function urlTakesRightEdge(at: { pathname: string; search: string }, pages: readonly string[]): boolean {
  return new URLSearchParams(at.search).has(DRILL_PARAMS.chart) && pages.some(page => matchPath(page, at.pathname) != null)
}

/** Takes the panel out of `params`, the rest kept, and returns them. */
export function withoutRightEdge(params: URLSearchParams): URLSearchParams {
  for (const name of Object.values(DRILL_PARAMS)) params.delete(name)
  return params
}
