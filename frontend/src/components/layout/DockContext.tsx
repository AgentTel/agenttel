import { createContext, useContext, useLayoutEffect, useMemo, useState, type ReactNode } from 'react'
import { useMediaQuery } from '@/hooks/useMediaQuery'

/** A panel docks at the window's right edge from this width, */
export const DOCK_FROM_PX = 1024
/** and only where the page beside it keeps at least this much: narrower, it's a sheet. */
export const DOCK_MIN_PAGE_PX = 560

interface DockValue {
  /** What the sidebar takes on the left. */
  inset: number
  /** The docked panel's width, or 0 with none. */
  width: number
  setWidth: (width: number) => void
}

const DockContext = createContext<DockValue | null>(null)

/** Holds the panel docked beside the page, so the page can make room for it. */
export function DockProvider({ inset, children }: { inset: number; children: ReactNode }) {
  const [width, setWidth] = useState(0)
  const value = useMemo(() => ({ inset, width, setWidth }), [inset, width])
  return <DockContext.Provider value={value}>{children}</DockContext.Provider>
}

/** The width the page leaves on its right for a docked panel: 0 with none. */
export function useDockedWidth(): number {
  return useContext(DockContext)?.width ?? 0
}

/**
 * A panel `width` px wide, docked at the window's right edge while `open`: the page narrows beside it.
 * It docks from 1024 px, where the page beside it still keeps 560 px; true when it does, false when
 * it should be a sheet instead.
 */
export function useDock(open: boolean, width: number): boolean {
  const dock = useContext(DockContext)
  const inset = dock?.inset ?? 0
  const wide = useMediaQuery(`(min-width: ${Math.max(DOCK_FROM_PX, inset + width + DOCK_MIN_PAGE_PX)}px)`)
  const docked = open && wide
  const setWidth = dock?.setWidth
  // Before paint, so the page narrows in the frame the panel appears
  useLayoutEffect(() => {
    if (!setWidth || !docked) return
    setWidth(width)
    return () => setWidth(0)
  }, [setWidth, docked, width])
  return docked
}
