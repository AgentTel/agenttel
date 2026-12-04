import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode, type RefObject } from 'react'
import { useLocation } from 'react-router-dom'
import { takesFocus } from '../../lib/focus'
import { useMediaQuery } from '../../hooks/useMediaQuery'

const STORAGE_KEY = 'agenttel_sidebar_collapsed'

/** Tailwind's md: from there up the sidebar is always shown (md:translate-x-0); below it, it's the phone's drawer. */
export const MD_UP = '(min-width: 768px)'

/** The sidebar's id: the menu button names it as the drawer it opens and closes (aria-controls). */
export const SIDEBAR_ID = 'sidebar'

interface SidebarContextValue {
  collapsed: boolean
  mobileOpen: boolean
  toggle: () => void
  setMobileOpen: (open: boolean) => void
  /** Whether the sidebar is shown: always from md up, and below it while the drawer is open. Not shown, it's inert. */
  shown: boolean
  /**
   * Below md with the drawer open: its overlay covers everything but the top bar and the drawer, and the layers
   * under it (UnderDrawer) are inert.
   */
  drawerOpen: boolean
  /** The top bar's menu button, which opens and closes the phone's drawer. */
  menuButtonRef: RefObject<HTMLButtonElement>
  /**
   * The one rule for focus that belongs in the closed drawer: it goes to the menu button. The drawer uses it as it
   * closes with focus in it (or the window narrows below md with focus in the sidebar), and the chat panel as it
   * closes when its way back (its opener, then the sidebar's chat button) is in the closed drawer. A layer under the
   * drawer sends focus left in it there too, as the drawer opens. Moves focus there and says whether it took it: from
   * md up the button isn't rendered, so it doesn't. `ring` is takesFocus's: the chat panel says whether the button
   * shows its focus ring. Stable.
   */
  focusMenuButton: (ring?: boolean) => boolean
}

const SidebarContext = createContext<SidebarContextValue | null>(null)

export function SidebarProvider({ children }: { children: ReactNode }) {
  const [collapsed, setCollapsed] = useState(() => {
    try {
      return localStorage.getItem(STORAGE_KEY) === 'true'
    } catch {
      return false
    }
  })
  // The page the drawer was opened on: it's open only there. Moving to another page, by any way (a link in it, the
  // command palette, a notification, Back), closes it, in the render that draws the new page, so that page is never
  // drawn inert under its overlay. Focus in it goes to the menu button, as the drawer closes (focusMenuButton's
  // rule); focus elsewhere is the new page's to place. A page changing only its URL's query (its range) is the same
  // page, and leaves the drawer as it is. Widening past md closes it too, in the render that draws the wider window:
  // from md up the sidebar is always shown and there's no drawer, and none left open comes back open, overlay, inert
  // page and all, as the window narrows again.
  const { pathname } = useLocation()
  const mdUp = useMediaQuery(MD_UP)
  const [openOn, setOpenOn] = useState<string | null>(null)
  if (openOn !== null && (openOn !== pathname || mdUp)) setOpenOn(null)
  const mobileOpen = openOn === pathname
  const setMobileOpen = useCallback((open: boolean) => setOpenOn(open ? pathname : null), [pathname])
  const menuButtonRef = useRef<HTMLButtonElement>(null)

  useEffect(() => {
    try {
      localStorage.setItem(STORAGE_KEY, String(collapsed))
    } catch {
      // ignore
    }
  }, [collapsed])

  const toggle = useCallback(() => setCollapsed(c => !c), [])
  const focusMenuButton = useCallback((ring?: boolean) => takesFocus(menuButtonRef.current, ring), [])

  const value = useMemo<SidebarContextValue>(
    () => ({
      collapsed, mobileOpen, toggle, setMobileOpen,
      shown: mdUp || mobileOpen, drawerOpen: !mdUp && mobileOpen,
      menuButtonRef, focusMenuButton,
    }),
    [collapsed, mobileOpen, mdUp, toggle, setMobileOpen, focusMenuButton],
  )

  return <SidebarContext.Provider value={value}>{children}</SidebarContext.Provider>
}

export function useSidebar(): SidebarContextValue {
  const ctx = useContext(SidebarContext)
  if (!ctx) throw new Error('useSidebar must be used within <SidebarProvider>')
  return ctx
}
