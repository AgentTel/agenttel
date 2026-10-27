import { createContext, useContext, useEffect, useMemo, useState, type ReactNode } from 'react'
import { useLocation } from 'react-router-dom'

/**
 * Lets a page name itself in the top bar's breadcrumb ("SLOs / checkout availability")
 * instead of the URL's id. The label belongs to the path that set it, so it can't
 * linger on the next page.
 */
interface PageTitleContextValue {
  label: { pathname: string; text: string } | null
  setLabel: (label: { pathname: string; text: string } | null) => void
}

const PageTitleContext = createContext<PageTitleContextValue | null>(null)

export function PageTitleProvider({ children }: { children: ReactNode }) {
  const [label, setLabel] = useState<PageTitleContextValue['label']>(null)
  const value = useMemo(() => ({ label, setLabel }), [label])
  return <PageTitleContext.Provider value={value}>{children}</PageTitleContext.Provider>
}

/** The current page's own breadcrumb label, if it set one. */
export function usePageLabel(): string | null {
  const ctx = useContext(PageTitleContext)
  const { pathname } = useLocation()
  return ctx?.label?.pathname === pathname ? ctx.label.text : null
}

/** Called by a page: show `text` in place of the URL's last segment. */
export function useSetPageLabel(text: string): void {
  const setLabel = useContext(PageTitleContext)?.setLabel
  const { pathname } = useLocation()
  useEffect(() => {
    if (!setLabel) return
    setLabel({ pathname, text })
    return () => setLabel(null)
  }, [setLabel, pathname, text])
}
