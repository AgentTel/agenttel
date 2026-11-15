import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode, type RefObject } from 'react'
import { takesFocus } from '../../lib/focus'

const STORAGE_KEY = 'agenttel_sidebar_collapsed'

interface SidebarContextValue {
  collapsed: boolean
  mobileOpen: boolean
  toggle: () => void
  setMobileOpen: (open: boolean) => void
  /** The top bar's menu button, which opens the phone's drawer. */
  menuButtonRef: RefObject<HTMLButtonElement>
  /**
   * The one rule for focus that belongs in the closed drawer: it goes to the menu button. The drawer uses it as it
   * closes with focus in it (or the window narrows below md with focus in the sidebar), and the chat panel as it
   * closes when its way back (its opener, then the sidebar's chat button) is in the closed drawer. Moves focus there
   * and says whether it took it: from md up the button isn't rendered, so it doesn't. Stable.
   */
  focusMenuButton: () => boolean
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
  const [mobileOpen, setMobileOpen] = useState(false)
  const menuButtonRef = useRef<HTMLButtonElement>(null)

  useEffect(() => {
    try {
      localStorage.setItem(STORAGE_KEY, String(collapsed))
    } catch {
      // ignore
    }
  }, [collapsed])

  const toggle = useCallback(() => setCollapsed(c => !c), [])
  const focusMenuButton = useCallback(() => takesFocus(menuButtonRef.current), [])

  const value = useMemo<SidebarContextValue>(
    () => ({ collapsed, mobileOpen, toggle, setMobileOpen, menuButtonRef, focusMenuButton }),
    [collapsed, mobileOpen, toggle, focusMenuButton],
  )

  return <SidebarContext.Provider value={value}>{children}</SidebarContext.Provider>
}

export function useSidebar(): SidebarContextValue {
  const ctx = useContext(SidebarContext)
  if (!ctx) throw new Error('useSidebar must be used within <SidebarProvider>')
  return ctx
}
