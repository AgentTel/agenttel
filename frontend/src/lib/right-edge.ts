/**
 * The window's right edge holds one panel at a time: the chat, or a panel a page keeps in its URL, so that a link, a
 * reload or Back opens it (a chart's drill-down, ?drill=errors). The URL's names for those panels live here: the
 * panel's state reads its own name from here, and the chat reads them to start closed on a link to one, since the app
 * draws the chat before the code of the page that opens the panel is in.
 */

/** The URL's name for the chart whose drill-down panel is open: ?drill=errors&dfrom=…&dto=…. */
export const DRILL_PARAM = 'drill'

/**
 * Whether a URL gives the right edge to a panel other than the chat: it names one, whether or not the page can open
 * it (a chart it doesn't have, buckets outside its data, a read that fails).
 */
export function urlTakesRightEdge(search: string): boolean {
  return new URLSearchParams(search).has(DRILL_PARAM)
}
