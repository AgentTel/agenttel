import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { useLocation, useNavigationType } from 'react-router-dom'

/** The element a URL's hash names ("#part"), if the page has it. */
function hashTarget(hash: string): HTMLElement | null {
  if (!hash) return null
  try {
    return document.getElementById(decodeURIComponent(hash.slice(1)))
  } catch {
    // A malformed escape names nothing
    return null
  }
}

function scrollWindowTo(y: number) {
  if (window.scrollY !== y) window.scrollTo(0, y)
}

// How long a page that comes back has to grow in, its data arriving; past that it stays where it got to
const RESTORE_WAIT_MS = 5000
// What the person does that leaves the page where it is, a restore still waiting or not. A wheel only if it scrolls
// up or down: a trackpad's swipe back can send its last sideways ones to the page it returns to
const INPUTS = ['wheel', 'touchstart', 'keydown', 'pointerdown'] as const

/**
 * The window scrolled to `y`, and, while the page is too short to get there, scrolled further each frame as it grows,
 * as the browser's own restoring does: a page that comes back on Back draws before its data is in when the query
 * cache has dropped it, or after a reload. Scroll anchoring is off meanwhile, or it would move the page on as what's
 * above the scroll grows in after it gets there. That ends after RESTORE_WAIT_MS, when the person scrolls, clicks or
 * types, or when what it returns is called (at the next change of page).
 */
function restoreScroll(y: number): () => void {
  scrollWindowTo(y)
  // There already: the page came back at its height
  if (Math.abs(window.scrollY - y) < 1) return () => {}
  const root = document.documentElement
  const anchoring = root.style.overflowAnchor
  root.style.overflowAnchor = 'none'
  let frame = 0
  let timer = 0
  const attempt = () => {
    scrollWindowTo(y)
    if (Math.abs(window.scrollY - y) >= 1) frame = requestAnimationFrame(attempt)
  }
  const stop = () => {
    cancelAnimationFrame(frame)
    window.clearTimeout(timer)
    for (const type of INPUTS) window.removeEventListener(type, input)
    root.style.overflowAnchor = anchoring
  }
  const input = (event: Event) => {
    if (!(event instanceof WheelEvent) || event.deltaY !== 0) stop()
  }
  timer = window.setTimeout(stop, RESTORE_WAIT_MS)
  for (const type of INPUTS) window.addEventListener(type, input, { passive: true })
  frame = requestAnimationFrame(attempt)
  return stop
}

// The tab's session storage keeps each entry's scroll while the document is gone (a reload, a visit to another
// site), so Back to an entry the app left still finds it, as React Router's own ScrollRestoration keeps them
const STORAGE_KEY = 'agenttel_page_scroll'

/** Each entry's scroll as the app last stored it in this tab; none if there's nothing to read. */
function storedPositions(): Map<string, number> {
  try {
    const stored: unknown = JSON.parse(sessionStorage.getItem(STORAGE_KEY) ?? '{}')
    if (stored === null || typeof stored !== 'object') return new Map()
    return new Map(Object.entries(stored).filter((entry): entry is [string, number] => typeof entry[1] === 'number'))
  } catch {
    return new Map()
  }
}

function storePositions(positions: Map<string, number>) {
  try {
    sessionStorage.setItem(STORAGE_KEY, JSON.stringify(Object.fromEntries(positions)))
  } catch {
    // Storage off or full: Back still puts a page back while the document lasts
  }
}

/**
 * The window's scroll as the page changes, keyed on the pathname. A link to another page opens it at its top, or at
 * the element its hash names; Back and Forward put a page back where it was, once it's tall enough again, and after
 * a reload too. A change to the query or the hash alone (a drill-down opened or closed, a filter, a tab) is the same
 * page, and this leaves its scroll alone.
 *
 * The window is what scrolls: the top bar is fixed above the document.
 */
export function PageScroll() {
  const location = useLocation()
  const action = useNavigationType()
  // Each history entry's scroll, by the entry's key: where it was when it was left. Stored when the document goes
  const [positions] = useState(storedPositions)
  const shown = useRef(location)
  // A page still being put back as it grows in. A change to its query (Traces writes its view into the URL as it
  // opens) leaves that going
  const restoring = useRef<(() => void) | null>(null)

  // The browser's own restoring runs on Back before the page it returns to is drawn, and can land somewhere else:
  // this does it instead. Leaving the document hands the entry it leaves back to the browser, so a reload of that
  // entry, or a return to it from another site, is the browser's, as it always was. Back from there to the app's
  // other entries is this component's again, from the stored positions
  useEffect(() => {
    const { history } = window
    const manual = () => { history.scrollRestoration = 'manual' }
    const leave = () => {
      storePositions(positions)
      history.scrollRestoration = 'auto'
    }
    manual()
    window.addEventListener('pagehide', leave)
    window.addEventListener('pageshow', manual)
    return () => {
      window.removeEventListener('pagehide', leave)
      window.removeEventListener('pageshow', manual)
      history.scrollRestoration = 'auto'
      restoring.current?.()
    }
  }, [positions])

  // Kept as it scrolls: by the time a new location renders, a shorter page may have cut the old scroll short
  useEffect(() => {
    const save = () => { positions.set(shown.current.key, window.scrollY) }
    window.addEventListener('scroll', save, { passive: true })
    return () => window.removeEventListener('scroll', save)
  }, [positions])

  // Before paint, so a new page never shows at the old one's scroll
  useLayoutEffect(() => {
    const previous = shown.current
    if (previous.key === location.key) return
    shown.current = location
    const samePage = location.pathname === previous.pathname
    if (!samePage) {
      restoring.current?.()
      restoring.current = null
    }
    // A link to a part of a page, this one or another. A hash followed natively comes as POP, with the browser
    // already scrolled to it
    const target = action !== 'POP' && (!samePage || location.hash !== previous.hash) ? hashTarget(location.hash) : null
    if (target) {
      target.scrollIntoView?.()
    } else if (samePage) {
      // Its new entry keeps the scroll the page has
      positions.set(location.key, window.scrollY)
    } else if (action === 'POP') {
      restoring.current = restoreScroll(positions.get(location.key) ?? 0)
    } else {
      scrollWindowTo(0)
    }
  }, [location, action, positions])

  return null
}
